import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import plistlib
import subprocess
import time
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx
import pytest

from ashen_review_bot import cnb, cli
from ashen_review_bot.config import Config
from ashen_review_bot.credential_page import CredentialPage
from ashen_review_bot.handover import claim_idle
from ashen_review_bot.lark import Lark
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.scheduled_pr import ScheduledPR
from ashen_review_bot.store import Store


@pytest.fixture
def page(tmp_path, monkeypatch):
    config = Config('cli_test', 'oc_group', 'ou_bot', 'test/repo', tmp_path / 'source', tmp_path,
                    scheduled_pr_enabled=True, credential_page_enabled=True, credential_contact_id='ou_marco')
    monkeypatch.setenv(config.scheduled_pr_token_env, 'fixture-only')
    monkeypatch.delenv(config.scheduled_pr_token_env)
    monkeypatch.setenv('SXDEVOPS_TOKEN', 'approver-test')
    store = Store(tmp_path / 'queue.sqlite3')
    scheduler = ScheduledPR(config, store)
    monkeypatch.setattr(scheduler, 'verify_connection', AsyncMock())
    lark = Lark(config)
    monkeypatch.setattr(lark, 'credential_notice', AsyncMock(return_value='om_notice'))
    monkeypatch.setattr(lark, 'credential_notice_readback', AsyncMock(return_value=True))
    page = CredentialPage(config, store, scheduler, lark)
    page.boot, page.origin = 'boot-1', 'http://192.0.2.61:8766'
    return page


def test_submit_validates_without_mutating_live_identity_and_resumes_immediately(page):
    async def verify(*, token):
        assert token == 'teammate-test'
        assert not page.ready
        assert os.environ['SXDEVOPS_TOKEN'] == 'approver-test'
        assert page.store.get('credential_submission_running') is True
    page.scheduler.verify_connection = verify
    page.episode()
    page.store.set('scheduled_pr', {'next_check_at': time.time() + 600})
    assert asyncio.run(page.submit('teammate-test'))[0] == 200
    assert page.ready and page.store.get('scheduled_pr')['next_check_at'] == 0
    assert page.store.get('credential_notice')['resolved'] is True
    assert not page.store.get('credential_submission_running')
    assert os.environ['SXDEVOPS_TOKEN'] == 'approver-test'
    assert 'teammate-test' not in page.render()
    assert 'teammate-test' not in '\n'.join(page.store.db.iterdump())


def test_invalid_token_never_enters_env_store_or_response(page, caplog):
    page.scheduler.verify_connection.side_effect = ProcessFailure('secret-should-not-echo')
    status, body = asyncio.run(page.submit('secret-should-not-echo'))
    assert status == 400 and not page.ready
    assert 'secret-should-not-echo' not in body + caplog.text + '\n'.join(page.store.db.iterdump())


def test_parallel_submit_validates_and_installs_only_once(page):
    async def run():
        return await asyncio.gather(page.submit('first-test'), page.submit('second-test'))
    result = asyncio.run(run())
    assert [r[0] for r in result] == [200, 409]
    page.scheduler.verify_connection.assert_awaited_once_with(token='first-test')


def test_reminder_once_across_polls_and_service_restart_then_new_boot(page):
    async def run():
        await page.notify_once()
        for _ in range(3):
            await page.notify_once()
        restarted = CredentialPage(page.config, Store(page.config.data_dir / 'queue.sqlite3'), page.scheduler, page.lark)
        restarted.boot, restarted.origin = page.boot, page.origin
        await restarted.notify_once()
        assert page.lark.credential_notice.await_count == 1
        restarted.boot = 'boot-2'
        await restarted.notify_once()
        assert page.lark.credential_notice.await_count == 2
    asyncio.run(run())
    assert page.store.get('credential_notice')['state'] == 'sent'


def test_missing_after_success_starts_one_new_reminder(page, monkeypatch):
    async def run():
        await page.notify_once()
        await page.submit('teammate-test')
        monkeypatch.delenv(page.config.scheduled_pr_token_env)
        await page.notify_once()
        await page.notify_once()
    asyncio.run(run())
    assert page.lark.credential_notice.await_count == 2


def test_send_timeout_reuses_same_idempotency_key_with_bounded_retries(page):
    page.lark.credential_notice.side_effect = TimeoutError()
    async def run():
        for _ in range(5):
            await page.notify_once()
            page.store.set('credential_notice', {**page.store.get('credential_notice'), 'next_at': 0})
    asyncio.run(run())
    keys = [c.args[1] for c in page.lark.credential_notice.await_args_list]
    assert len(keys) == 3 and len(set(keys)) == 1
    assert page.store.get('credential_notice')['state'] == 'unknown'


def test_unconfirmed_send_past_dedup_window_never_reposts(page):
    note = page.episode()
    page.store.set('credential_notice', {**note, 'attempts': 1, 'first_try': time.time() - 3400})
    asyncio.run(page.notify_once())
    page.lark.credential_notice.assert_not_awaited()
    assert page.store.get('credential_notice')['state'] == 'unknown'


def test_readback_failure_only_retries_readback(page):
    page.lark.credential_notice_readback.side_effect = [TimeoutError(), True]
    async def run():
        await page.notify_once()
        page.store.set('credential_notice', {**page.store.get('credential_notice'), 'next_at': 0})
        await page.notify_once()
    asyncio.run(run())
    assert page.lark.credential_notice.await_count == 1
    assert page.lark.credential_notice_readback.await_count == 2
    assert page.store.get('credential_notice')['state'] == 'sent'


def test_fill_during_notice_send_preserves_resolved_episode(page):
    async def send(*args):
        await page.submit('teammate-test')
        return 'om_notice'
    page.lark.credential_notice.side_effect = send
    asyncio.run(page.notify_once())
    assert page.store.get('credential_notice')['resolved'] is True


@pytest.mark.parametrize('flag', ['credential_submission_running', 'credential_notice_running'])
def test_handover_waits_for_credential_operations(page, flag):
    page.store.set('health', {'pid': 123, 'listener': 'ready', 'heartbeat': time.time()})
    page.store.set(flag, True)
    assert claim_idle(page.store, 123) is None
    page.store.set(flag, False)
    assert claim_idle(page.store, 123) is not None


def test_stopping_service_accepts_no_new_submission_or_notice(page):
    page.store.set('stop_requested', True)
    async def run():
        assert (await page.submit('teammate-test'))[0] == 503
        await page.notify_once()
    asyncio.run(run())
    page.scheduler.verify_connection.assert_not_awaited()
    page.lark.credential_notice.assert_not_awaited()


def test_http_form_get_rejection_and_success(page):
    async def run():
        server = await asyncio.start_server(page.handle, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        async def request(method='GET', path='/pr-token', body=None, origin=None):
            reader, writer = await asyncio.open_connection('127.0.0.1', port)
            raw = urlencode(body or {}).encode()
            headers = f'{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
            if origin:
                headers += f'Origin: {origin}\r\n'
            headers += f'Content-Type: application/x-www-form-urlencoded\r\nContent-Length: {len(raw)}\r\n\r\n'
            writer.write(headers.encode() + raw)
            await writer.drain()
            result = (await reader.read()).decode()
            writer.close()
            await writer.wait_closed()
            return result
        try:
            initial = await request()
            assert initial.startswith('HTTP/1.1 200') and 'type="password"' in initial
            assert 'Cache-Control: no-store' in initial
            # Native form POSTs send Origin: null under no-referrer. Keep the
            # actual page policy compatible with same-origin form validation.
            assert 'Referrer-Policy: same-origin' in initial
            stale = await request('POST', body={'csrf': 'invalid', 'token': 'teammate-test'})
            assert stale.startswith('HTTP/1.1 400') and '页面已更新' in stale
            for origin in ('null', 'http://other'):
                rejected = await request('POST', body={'csrf': page.csrf, 'token': 'teammate-test'}, origin=origin)
                assert rejected.startswith('HTTP/1.1 400') and '页面来源校验未通过' in rejected
                assert 'teammate-test' not in rejected
            page.scheduler.verify_connection.assert_not_awaited()
            result = await request('POST', body={'csrf': page.csrf, 'token': 'teammate-test'}, origin=f'http://127.0.0.1:{port}')
            assert result.startswith('HTTP/1.1 200') and '定时提单已恢复' in result
            assert 'teammate-test' not in result
            assert '"credential_ready": true' in await request(path='/health')
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(run())


@pytest.mark.parametrize('reject,cleared', [(True, True), (False, False)])
def test_scheduler_auth_rejection_reopens_form_but_timeout_keeps_token(page, monkeypatch, reject, cleared):
    monkeypatch.setenv(page.config.scheduled_pr_token_env, 'teammate-test')
    async def run():
        stop = asyncio.Event()
        async def check():
            stop.set()
            if reject:
                response = httpx.Response(401, request=httpx.Request('GET', 'http://test'))
                raise ExceptionGroup('mcp', [httpx.HTTPStatusError('denied', request=response.request, response=response)])
            raise TimeoutError()
        monkeypatch.setattr(page.scheduler, 'check', check)
        await page.scheduler.run(stop)
    asyncio.run(run())
    assert page.ready is not cleared
    assert page.store.get('scheduled_pr')['state'] == ('missing_credential' if reject else 'error')


def test_explicit_validation_token_does_not_replace_original_env(monkeypatch):
    monkeypatch.setenv('SXDEVOPS_TOKEN', 'approver-test')
    headers = cnb.connection_headers({'bearer_token_env_var': 'SXDEVOPS_TOKEN'}, 'ASHEN_PR_SXDEVOPS_TOKEN', 'teammate-test')
    assert headers['Authorization'] == 'Bearer teammate-test'
    assert os.environ.get('ASHEN_PR_SXDEVOPS_TOKEN') is None
    with pytest.raises(ProcessFailure, match='相同'):
        cnb.connection_headers({'bearer_token_env_var': 'SXDEVOPS_TOKEN'}, 'ASHEN_PR_SXDEVOPS_TOKEN', 'approver-test')


def test_launchd_can_install_for_next_login_without_cnb_token_or_stopping_service(page, monkeypatch, tmp_path):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b'', b'')
    monkeypatch.setattr(cli.subprocess, 'run', run)
    result = cli.launchd(page.config, tmp_path / 'config.toml', True, next_login=True)
    assert result['starts_at'] == 'next_login'
    assert len(calls) == 1 and '--bot-only' in calls[0][0][-1]
    assert 'SXDEVOPS_TOKEN' not in calls[0][1]['env']
    data = plistlib.loads(Path(result['installed']).read_bytes())
    assert data['RunAtLoad'] is True and 'token' not in json.dumps(data).lower()


def test_bot_only_doctor_never_calls_cnb(page, monkeypatch):
    monkeypatch.setattr(Lark, 'identity', AsyncMock(return_value={'identity': 'bot'}))
    mock = AsyncMock(side_effect=AssertionError('must not require CNB'))
    monkeypatch.setattr(cnb, 'snapshot', mock)
    assert asyncio.run(cli.doctor(page.config, bot_only=True))['lark']['identity'] == 'bot'
    mock.assert_not_awaited()


def test_saved_creator_credential_survives_restart_without_changing_approver(page, monkeypatch):
    from ashen_review_bot import credentials
    page.config = replace(page.config, scheduled_pr_credentials_file=page.config.data_dir / 'pr-credentials.toml')
    assert asyncio.run(page.submit('persisted-teammate-test'))[0] == 200
    assert page.config.scheduled_pr_credentials_file.stat().st_mode & 0o777 == 0o600
    monkeypatch.delenv(page.config.scheduled_pr_token_env)
    assert credentials.load(page.config) is True
    assert os.environ.get(page.config.scheduled_pr_token_env) == 'persisted-teammate-test'
    assert os.environ.get('SXDEVOPS_TOKEN') == 'approver-test'
    credentials.invalidate(page.config, 'persisted-teammate-test')
    monkeypatch.delenv(page.config.scheduled_pr_token_env)
    assert credentials.load(page.config) is False


def test_group_notice_disabled_never_sends_even_when_token_missing(page):
    page.config = replace(page.config, credential_notify_group=False)
    asyncio.run(page.notify_once())
    page.lark.credential_notice.assert_not_awaited()
    assert page.store.get('credential_notice') is None


def test_failed_local_save_does_not_report_success(page, monkeypatch):
    from ashen_review_bot import credentials
    def fail(*args, **kwargs):
        raise OSError('disk test')
    monkeypatch.setattr(credentials, 'save', fail)
    status, message = asyncio.run(page.submit('teammate-test'))
    assert status == 503 and '保存失败' in message and not page.ready


def test_page_displays_both_routes_interval_and_local_storage(page):
    page.config = replace(page.config, scheduled_pr_routes=[{'head':'feat-ca','base':'pavo-dev'},{'head':'pavo-dev','base':'main'}],
                          scheduled_pr_credentials_file=page.config.data_dir / 'pr-credentials.toml')
    body = page.render()
    assert 'feat-ca → pavo-dev；pavo-dev → main' in body
    assert '每 3 分钟检查' in body and '重启后自动读取' in body
