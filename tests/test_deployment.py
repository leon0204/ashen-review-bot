import asyncio
from dataclasses import replace
import json
import time

import pytest

from ashen_review_bot.config import Config
from ashen_review_bot.deploy_build import CNBBrowser, build_sn, extract_image, extract_tag
from ashen_review_bot.deploy_cards import BRANCH_LIMIT, FORM_VERSION, deployment_card
from ashen_review_bot.deploy_catalog import REPO, ENVIRONMENTS, image_tag, pipeline_url
from ashen_review_bot.deployment import Deployment
from ashen_review_bot.events import DeploymentRequest, parse_event
from ashen_review_bot.handover import claim_idle
from ashen_review_bot.process import ProcessFailure
from ashen_review_bot.service import Service
from ashen_review_bot.store import Store

SHA = "a" * 40
SERVICE = "kw-pixa-service"


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", REPO, tmp_path / "source", tmp_path,
                  private_user_id="ou_owner", deployment_enabled=True, deployment_browser_login_saved=True)


def dm(**kwargs):
    return dict(type="im.message.receive_v1", chat_type="p2p", chat_id="oc_private", sender_type="user",
                sender_id="ou_owner", message_type="text", message_id="om_request", content="构建部署", **kwargs)


def group(**updates):
    return {**dm(), "chat_type": "group", "chat_id": "oc_group", "sender_id": "ou_colleague",
            "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "阿审"}],
            "content": "@_user_1 cicd", **updates}


def form_event(**kwargs):
    result = {"type": "card.action.trigger", "host": "im_message", "operator_id": "ou_owner", "chat_id": "oc_private",
            "event_id": "event_1", "message_id": "om_card", "action_tag": "button", "action_name": "deploy",
            "form_value": json.dumps({"branch": "pavo-dev", "selected_services": [SERVICE], "environment": "dev", "silent": True}), **kwargs}
    try:
        form = json.loads(result['form_value'])
    except (ValueError, TypeError):
        return result
    if isinstance(form, dict):
        form.setdefault('mode', 'build_deploy')
        result['form_value'] = json.dumps(form)
    return result


def ready_form(config, in_group=False):
    svc = Service(config)
    svc.accept(group() if in_group else dm())
    job = svc.store.claim_deployment()
    svc.store.deployment_form(job, "form", deployment_card("pavo-dev", SHA, [SERVICE]),
                              branch="pavo-dev", sha=SHA, services=[SERVICE], branches={"pavo-dev": SHA, "feature/pavo-work": "b"*40},
                              shown_branches=["pavo-dev", "feature/pavo-work"])
    item = svc.store.next_delivery(5)
    svc.store.delivered(item, "om_card")
    return svc, job


def test_command_accepts_owner_private_or_mentioned_group(config):
    assert isinstance(parse_event(dm(), config), DeploymentRequest)
    assert parse_event({**dm(), "sender_id": "ou_other"}, config) is None
    assert isinstance(parse_event(group(), config), DeploymentRequest)


def test_forms_have_fixed_repo_mode_tag_and_three_exact_environments():
    card = deployment_card("pavo-dev", SHA, [SERVICE])
    fields = list(walk(card))
    env = next(e for e in fields if e.get("name") == "environment")
    assert [o["value"] for o in env["options"]] == ["dev", "test_cn", "test"]
    assert next(e for e in fields if e.get("name") == "silent")["checked"] is True
    assert all(e.get("name") != "repo" for e in fields)
    assert next(e for e in fields if e.get('name') == 'image_tag')['max_length'] == 128
    assert [o['value'] for o in next(e for e in fields if e.get('name') == 'mode')['options']] == ['build_deploy','deploy_only']
    assert len(set(pipeline_url(e) for e in ENVIRONMENTS)) == 3
    assert '"schema": "2.0"' in json.dumps(card)
    multi = next(e for e in fields if e.get("name") == "selected_services")
    assert multi["tag"] == "multi_select_static"
    assert next(e for e in fields if e.get("name") == "branch")["initial_option"] == "pavo-dev"
    assert sum(e.get("type") == "primary_filled" for e in fields) == 1
    assert not any(e.get("required") for e in fields)  # refreshing an incomplete form must remain possible
    branches = ["feature/" + str(i) + "a"*180 for i in range(BRANCH_LIMIT)]
    worst = deployment_card(branches[0], SHA, ["kw-example-service-"+str(i)+"-service" for i in range(40)], branches=branches)
    assert len(json.dumps(worst, ensure_ascii=False).encode()) < 30000


@pytest.mark.parametrize("mutation", [{"operator_id": "ou_other"}, {"chat_id": "oc_other"},
    {"message_id": "om_forward"}, {"host": "im_top_notice"}, {"action_tag": "input"},
    {"form_value": "not-json"}, {"form_value": json.dumps({"branch": "pavo-dev", "selected_services": [SERVICE], "environment": "prod", "silent": True})},
    {"form_value": json.dumps({"branch": "pavo-dev", "selected_services": [SERVICE], "environment": "dev", "silent": "false"})},
    {"form_value": json.dumps({"branch": "pavo-dev", "selected_services": ["$(touch /tmp/pwned)"], "environment": "dev", "silent": True})}])
def test_card_identity_and_server_side_fields_fail_closed(config, mutation):
    svc, job = ready_form(config)
    svc.accept(form_event(**mutation))
    assert svc.store.deployment(job["message_id"])["state"] == "form"


def test_submit_dedup_and_restart_preserve_silent_choice_and_route(config):
    svc, job = ready_form(config)
    event = form_event(form_value=json.dumps({"branch": "pavo-dev", "selected_services": [SERVICE], "environment": "test_cn", "silent": False}))
    svc.accept(event)
    svc.accept(event)
    svc.accept({**event, "event_id": "event_2"})
    svc.store.db.close()
    store = Store(config.data_dir / "queue.sqlite3")
    resumed = store.claim_deployment()
    assert resumed["data"]["silent"] is False and resumed["data"]["environment"] == "test_cn"
    assert store.claim_deployment() is None
    assert store.db.execute("SELECT count(*) FROM deploy_jobs").fetchone()[0] == 1
    store.deployment_finished(resumed, "completed")
    for item in iter(lambda: store.next_delivery(5), None):
        if item["stage"] == "deploy-final":
            break
        assert item["stage"].startswith("deploy-progress-")
        store.delivered(item, "om_progress")
    assert item["chat_id"] == "oc_private" and item["stage"] == "deploy-final"


def test_expired_and_superseded_cards_cannot_start_work(config):
    svc, job = ready_form(config)
    svc.store.deployment_form(job, "form", deployment_card("pavo-dev", SHA, [SERVICE]))
    svc.accept(form_event())
    assert svc.store.deployment(job["message_id"])["state"] == "form"
    item = svc.store.next_delivery(5)
    svc.store.delivered(item, "om_cardnew")
    svc.store.deployment_state(job, "form", form_expires=time.time() - 1)
    svc.accept(form_event(message_id="om_cardnew"))
    assert svc.store.deployment(job["message_id"])["state"] == "expired"


@pytest.mark.parametrize("state", ["build_intent", "building", "built", "deploy_intent", "deploying"])
def test_interrupted_writes_are_never_replayed_and_handover_waits(config, state):
    svc, job = ready_form(config)
    svc.store.set("health", {"pid": 123, "listener": "ready", "heartbeat": time.time()})
    svc.store.deployment_state(job, state)
    assert claim_idle(svc.store, 123) is None
    svc.store.recover_deployments()
    assert svc.store.deployment(job["message_id"])["state"] == "unknown"
    assert svc.store.claim_deployment() is None
    assert svc.store.db.execute("SELECT count(*) FROM outbox WHERE stage='deploy-final'").fetchone()[0] == 1
    svc.store.recover_deployments()
    assert svc.store.db.execute("SELECT count(*) FROM outbox WHERE stage='deploy-final'").fetchone()[0] == 1


def walk(value):
    if isinstance(value, dict):
        yield value
        for item in value.values(): yield from walk(item)
    elif isinstance(value, list):
        for item in value: yield from walk(item)


def test_branch_refresh_preserves_valid_selections_and_removes_unavailable_services(config):
    svc, job = ready_form(config)
    class Catalog:
        async def branches(self): return {"pavo-dev": SHA, "feature/pavo-work": "b"*40, "main": "c"*40}
        async def services(self, branch, sha):
            assert (branch, sha) == ("feature/pavo-work", "b"*40)
            return ["kw-user-service"]
    runner = Deployment(config, svc.store, catalog=Catalog())
    svc.accept(form_event(action_name="refresh", form_value=json.dumps({"branch":"feature/pavo-work",
        "branch_query":"feature", "selected_services":[SERVICE], "environment":"test_cn", "silent":False})))
    asyncio.run(runner.handle(svc.store.claim_deployment()))
    result = svc.store.deployment(job["message_id"])
    assert result["state"] == "form" and result["data"]["services"] == ["kw-user-service"]
    assert result["data"]["selected_services"] == []
    assert result["data"]["environment"] == "test_cn" and result["data"]["silent"] is False
    assert result["data"]["branch"] == "feature/pavo-work" and result["data"]["sha"] == "b"*40
    card = json.loads(svc.store.next_delivery(5)["body"])
    assert "已移除" in str(card)


def test_changed_branch_stops_before_build_or_browser(config):
    svc, job = ready_form(config)
    svc.accept(form_event())
    class Catalog:
        async def branches(self): return {"pavo-dev": "b"*40}
    class Builder:
        async def preflight(self, job): pytest.fail("build must not be called")
    with pytest.raises(ProcessFailure, match="分支已更新"):
        asyncio.run(Deployment(config, svc.store, catalog=Catalog(), builder=Builder()).handle(svc.store.claim_deployment()))


def test_actual_image_evidence_cannot_use_other_service_or_commit():
    tag = image_tag("feature/demo", SHA)
    image = f"docker.cnb.cool/{REPO}/{SERVICE}:{tag}"
    assert extract_image([f"IMAGE: {image}"], SERVICE, tag) == image
    for lines in [[image.replace(SERVICE, "kw-agent-pixa-service")], [image.replace(SHA, "b"*40)], ["echo IMAGE: ${IMAGE}"]]:
        with pytest.raises(ProcessFailure): extract_image(lines, SERVICE, tag)



def test_image_tag_is_read_from_successful_page_not_full_image_address():
    content = f"构建 {SERVICE}:pavo-dev-{SHA} 版本的服务镜像"
    assert extract_tag(content, SERVICE, "pavo-dev", SHA) == f"pavo-dev-{SHA}"
    for wrong in [content.replace(SHA, "b"*40), content.replace(SERVICE, "kw-agent-pixa-service"), ""]:
        with pytest.raises(ProcessFailure):
            extract_tag(wrong, SERVICE, "pavo-dev", SHA)
    assert build_sn(f"https://cnb.cool/{REPO}/-/build/logs/cnb-example#001") == "cnb-example"
    for url in [f"https://evil.example/{REPO}/-/build/logs/cnb-example", f"https://cnb.cool/{REPO}/-/build/logs/", f"https://cnb.cool/{REPO}/-/build/logs/cnb-example?fake=1"]:
        assert build_sn(url) is None


def test_deploy_result_requires_same_run_image_and_service_rollout():
    from ashen_review_bot.deploy_browser import verify_rollout
    title = ENVIRONMENTS["dev"][1]
    image = f"docker.cnb.cool/{REPO}/{SERVICE}:pavo-dev-{SHA}"
    body = f'{title} # 921\n{image}\ndeployment "{SERVICE}" successfully rolled out'
    data = {"image": image, "service": SERVICE}
    assert verify_rollout(body, title, 921, data)
    for wrong in [body.replace("# 921", "# 922"), body.replace(SHA, "b"*40),
                  body.replace(f'deployment "{SERVICE}"', 'deployment "kw-user-service"'),
                  body.replace("successfully rolled out", "waiting for rollout")]:
        assert not verify_rollout(wrong, title, 921, data)


@pytest.mark.parametrize("submit_failure", [False, True])
def test_browser_build_checkpoints_before_one_click_and_binds_child_image(submit_failure):
    from types import SimpleNamespace
    calls, clicks = [], []
    image = f"docker.cnb.cool/{REPO}/{SERVICE}:pavo-dev-{SHA}"
    class Element:
        async def click(self): calls.append("echo env")
        async def inner_text(self):
            return f"构建 {SERVICE}:pavo-dev-{SHA} 版本的服务镜像\nIMAGE: {image}"
    class Page:
        url = f"https://cnb.cool/{REPO}/-/build/logs/cnb-child"
        def get_by_text(self, *a, **kw): return Element()
        def locator(self, *a): return Element()
    class Submit:
        async def click(self):
            assert calls[-1] == "build_intent"
            clicks.append(True)
            if submit_failure: raise RuntimeError("browser disconnected after click")
    class Form:
        def get_by_role(self, role, **kwargs):
            assert kwargs["name"] == "构建指定服务镜像"
            return Submit()
    class Builder(CNBBrowser):
        async def prepare(self, data): return Page(), Form()
        async def submitted_page(self, source, previous): return source, "cnb-parent"
        async def wait_success(self, page, data, **kwargs): calls.append("verified child" if kwargs.get("child") else "verified parent")
        async def child_page(self, parent, data): return Page()
        async def read_images(self, child, data):
            calls.append("read images")
            return {SERVICE: {"image": image, "image_tag": f"pavo-dev-{SHA}"}}
    job = {"data": {"branch": "pavo-dev", "sha": SHA, "service": SERVICE}}
    def checkpoint(state, **updates):
        calls.append(state)
        job["data"].update(updates)
    operation = Builder(SimpleNamespace(pages=[])).run(job, checkpoint)
    if submit_failure:
        with pytest.raises(RuntimeError): asyncio.run(operation)
        assert calls == ["build_intent"]
    else:
        assert asyncio.run(operation)[SERVICE]["image"] == image
        assert calls == ["build_intent", "building", "verified parent", "building", "verified child", "read images", "built"]
        assert job["data"]["images"][SERVICE]["image_tag"] == f"pavo-dev-{SHA}"
        assert job["data"]["child_build_url"].endswith("cnb-child")
    assert len(clicks) == 1


@pytest.mark.parametrize("arbess_ready", [False, True])
def test_web_flow_preflights_both_sites_then_deploys_actual_tag_and_notifies_once(config, monkeypatch, arbess_ready):
    from contextlib import asynccontextmanager
    import ashen_review_bot.deployment as module
    svc, job = ready_form(config)
    svc.accept(form_event())
    calls = []
    class Catalog:
        async def branches(self): return {"pavo-dev": SHA}
        async def services(self, branch, sha): return [SERVICE]
    class Builder:
        async def preflight(self, job): calls.append("cnb check")
        async def run(self, job, checkpoint):
            calls.append("build")
            checkpoint("built", images={SERVICE: {"image_tag":f"pavo-dev-{SHA}", "image":f"docker.cnb.cool/{REPO}/{SERVICE}:pavo-dev-{SHA}"}})
    class Arbess:
        def __init__(self, context): pass
        async def preflight(self, job):
            calls.append("arbess check")
            if not arbess_ready: raise ProcessFailure("login expired")
        async def run(self, job, checkpoint):
            assert job["data"]["image_tag"] == f"pavo-dev-{SHA}"
            calls.append("deploy")
            checkpoint("deploying", deploy_run=123, deploy_url=pipeline_url("dev", "history"))
    @asynccontextmanager
    async def session(config, silent):
        assert silent is True
        yield object()
    monkeypatch.setattr(module, "browser_session", session)
    monkeypatch.setattr(module, "ArbessBrowser", Arbess)
    runner = Deployment(config, svc.store, catalog=Catalog(), builder=Builder())
    if arbess_ready:
        asyncio.run(runner.handle(svc.store.claim_deployment()))
        assert calls == ["cnb check", "arbess check", "build", "deploy"]
        assert svc.store.deployment(job["message_id"])["state"] == "completed"
        assert svc.store.db.execute("SELECT count(*) FROM outbox WHERE stage='deploy-final'").fetchone()[0] == 1
    else:
        with pytest.raises(ProcessFailure, match="login expired"):
            asyncio.run(runner.handle(svc.store.claim_deployment()))
        assert calls == ["cnb check", "arbess check"]
        assert svc.store.db.execute("SELECT count(*) FROM outbox WHERE stage='deploy-final'").fetchone()[0] == 0


@pytest.mark.parametrize("selection", [[], [SERVICE, SERVICE], ["kw-forged-service"], SERVICE, [None]])
def test_multi_selection_rejects_empty_duplicate_and_forged_services(config, selection):
    svc, job = ready_form(config)
    svc.accept(form_event(form_value=json.dumps({"branch":"pavo-dev", "selected_services":selection,
        "environment":"dev", "silent":True})))
    assert svc.store.deployment(job["message_id"])["state"] == "form"


def test_refresh_does_not_require_service_or_environment_and_never_executes(config):
    svc, job = ready_form(config)
    svc.accept(form_event(action_name="refresh", form_value=json.dumps({"branch":"feature/pavo-work",
        "selected_services":[], "branch_query":"work", "silent":True})))
    saved = svc.store.deployment(job["message_id"])
    assert saved["state"] == "catalog_queued"
    assert saved["data"]["branch"] == "feature/pavo-work" and saved["data"]["sha"] == "b"*40
    assert "submitted" not in saved["data"]


def test_branch_can_change_in_final_submit_and_services_are_revalidated_before_browser(config):
    svc, job = ready_form(config)
    svc.accept(form_event(form_value=json.dumps({"branch":"feature/pavo-work", "selected_services":[SERVICE],
        "environment":"dev", "silent":True})))
    claimed = svc.store.claim_deployment()
    assert claimed["data"]["branch"] == "feature/pavo-work" and claimed["data"]["sha"] == "b"*40
    class Catalog:
        async def branches(self): return {"pavo-dev": SHA, "feature/pavo-work":"b"*40}
        async def services(self, branch, sha):
            assert (branch, sha) == ("feature/pavo-work", "b"*40)
            return ["kw-user-service"]
    with pytest.raises(ProcessFailure, match="不存在这些服务"):
        asyncio.run(Deployment(config, svc.store, catalog=Catalog()).handle(claimed))
    assert not claimed["data"].get("results")


def test_upgrade_refreshes_only_unexpired_legacy_drafts_and_old_buttons_cannot_submit(config):
    svc, job = ready_form(config)
    svc.store.deployment_state(job, "form", form_version=1)
    svc.store.recover_deployments()
    assert svc.store.deployment(job["message_id"])["state"] == "catalog_queued"
    svc.accept(form_event())
    assert svc.store.deployment(job["message_id"])["state"] == "catalog_queued"
    svc.store.deployment_state(job, "form", form_version=1, form_expires=time.time()-1)
    svc.store.recover_deployments()
    assert svc.store.deployment(job["message_id"])["state"] == "expired"


@pytest.mark.parametrize("failure", [None, "build", "deploy"])
@pytest.mark.parametrize("in_group", [False, True])
def test_multi_service_order_failure_ledger_and_single_final_notice(config, monkeypatch, failure, in_group):
    from contextlib import asynccontextmanager
    import ashen_review_bot.deployment as module
    selected = [SERVICE, "kw-agent-pixa-service", "kw-user-service"]
    svc, job = ready_form(config, in_group)
    svc.store.deployment_state(job, "form", services=selected)
    svc.accept(form_event(operator_id=job['sender_id'], chat_id=job['chat_id'], form_value=json.dumps({"branch":"pavo-dev", "selected_services":selected,
        "environment":"dev", "silent":False})))
    calls, stop = [], asyncio.Event()
    class Catalog:
        async def branches(self): return {"pavo-dev": SHA}
        async def services(self, branch, sha): return selected
    class Builder:
        async def preflight(self, unit):
            assert unit["data"]["selected_services"] == selected
            calls.append(("check-build", tuple(selected)))
        async def run(self, unit, checkpoint):
            assert unit["data"]["selected_services"] == selected
            assert len([c for c in calls if c[0].startswith("check")]) == 4
            calls.append(("build", tuple(selected)))
            checkpoint("build_intent")
            if failure == "build":
                stop.set()
                raise ProcessFailure("build interrupted")
            checkpoint("built", images={s: {"image_tag":f"pavo-dev-{SHA}", "image":f"docker.cnb.cool/{REPO}/{s}:pavo-dev-{SHA}"} for s in selected},
                       build_url=f"https://cnb.cool/{REPO}/-/build/logs/cnb-batch")
    class Arbess:
        def __init__(self, context): pass
        async def preflight(self, unit): calls.append(("check-deploy",unit["data"]["service"]))
        async def run(self, unit, checkpoint):
            service=unit["data"]["service"]
            assert unit["data"]["image"] == f"docker.cnb.cool/{REPO}/{service}:pavo-dev-{SHA}"
            assert len([c for c in calls if c[0]=="build"]) == 1
            calls.append(("deploy", service))
            checkpoint("deploy_intent")
            if failure == "deploy" and service == selected[1]:
                stop.set()
                raise ProcessFailure("deploy interrupted")
            checkpoint("deploying", deploy_run=100+selected.index(service), deploy_url=pipeline_url("dev","history"))
            if service == selected[-1]: stop.set()
    @asynccontextmanager
    async def session(config, silent):
        assert silent is False
        yield object()
    monkeypatch.setattr(module, "browser_session", session)
    monkeypatch.setattr(module, "ArbessBrowser", Arbess)
    runner=Deployment(config,svc.store,catalog=Catalog(),builder=Builder())
    async def exercise():
        await asyncio.wait_for(runner.worker(stop), 3)
    asyncio.run(exercise())
    saved=svc.store.deployment(job["message_id"])
    phases=[r["state"] for r in saved["data"]["results"]]
    if failure == "build":
        assert phases == ["build_intent"]*3
        assert not any(c[0]=="deploy" for c in calls)
    elif failure == "deploy":
        assert phases == ["completed", "deploy_intent", "built"]
        assert [c[1] for c in calls if c[0]=="deploy"] == selected[:2]
    else:
        assert phases == ["completed"]*3 and saved["state"] == "completed"
        assert [c for c in calls if c[0] in ("build","deploy")] == [("build",tuple(selected)), *[("deploy",s) for s in selected]]
    notices=svc.store.db.execute("SELECT stage,body FROM outbox WHERE stage LIKE 'deploy-final%'").fetchall()
    assert len(notices)==1 and all(service in notices[0]["body"] for service in selected)
    svc.store.db.close()
    reopened=Store(config.data_dir/'queue.sqlite3')
    reopened.recover_deployments()
    assert reopened.claim_deployment() is None
    assert [r["state"] for r in reopened.deployment(job["message_id"])["data"]["results"]] == phases
    for item in iter(lambda: reopened.next_delivery(5), None):
        assert (item['message_id'], item['chat_id'], item['sender_id'], item['chat_type']) == (
            job['message_id'], job['chat_id'], job['sender_id'], 'group' if in_group else 'p2p')
        reopened.delivered(item, 'om_notice' + str(item['id']))


@pytest.mark.parametrize("visible_at, succeeds", [(590, True), (601, False)])
def test_submission_waits_ten_minutes_and_uses_only_this_dialog_or_new_tab(monkeypatch, visible_at, succeeds):
    from types import SimpleNamespace
    import ashen_review_bot.deploy_build as module
    clock = [0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    async def sleep(seconds): clock[0] += seconds
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    url = f"https://cnb.cool/{REPO}/-/build/logs/cnb-current"
    class Element:
        def filter(self, **kwargs): return self
        def locator(self, selector): return self
        async def evaluate_all(self, script):
            return [{"url": url, "text": "cnb-current"}] if clock[0] >= visible_at else []
    class Page:
        url = f"https://cnb.cool/{REPO}/-/tree/pavo-dev"
        def locator(self, selector):
            assert selector == ".t-dialog:visible"
            return Element()
        async def goto(self, value, **kwargs): self.url = value
    source, unrelated = Page(), Page()
    unrelated.url = url.replace("current", "other")
    async def new_page(): return Page()
    context = SimpleNamespace(pages=[source, unrelated], new_page=new_page)
    operation = CNBBrowser(context).submitted_page(source, {source, unrelated})
    if succeeds:
        page, sn = asyncio.run(operation)
        assert page.url == url and sn == "cnb-current" and clock[0] == 590
    else:
        with pytest.raises(ProcessFailure, match="10 分钟"):
            asyncio.run(operation)
        assert clock[0] == 600


def test_key_progress_is_durable_deduplicated_and_private(config):
    svc, original = ready_form(config)
    svc.accept(form_event())
    svc.accept(form_event(event_id="event_repeat"))
    job = svc.store.claim_deployment()
    results = [{"service": SERVICE, "state": "building"}]
    svc.store.deployment_state(job, "build_intent", results=results)
    svc.store.deployment_state(job, "building", results=results, build_url="https://cnb.cool/run")
    svc.store.deployment_state(job, "building", child_build_url="https://cnb.cool/child")
    rows = svc.store.db.execute("SELECT stage FROM outbox WHERE stage LIKE 'deploy-progress-%'").fetchall()
    assert sorted(r[0] for r in rows) == ['deploy-progress-build_intent-0', 'deploy-progress-building-0', 'deploy-progress-queued-0']
    svc.store.db.close()
    store = Store(config.data_dir / "queue.sqlite3")
    for _ in rows:
        item = store.next_delivery(5)
        assert item["chat_id"] == "oc_private" and item["sender_id"] == "ou_owner"
        assert item["message_id"] == original["message_id"]
        store.delivered(item, "om_progress" + str(item['id']))
    assert store.next_delivery(5) is None


@pytest.mark.parametrize("command", ["部署进度", "查询部署进度", "构建状态", "发布状态"])
def test_private_deploy_status_never_starts_analysis_or_new_build(config, command):
    svc, job = ready_form(config)
    svc.accept(form_event())
    svc.accept({**dm(), "message_id": "om_query", "content": command})
    reply = svc.store.db.execute("SELECT body FROM outbox WHERE message_id='om_query'").fetchone()[0]
    assert "已受理" in reply and "pavo-dev" in reply and SERVICE in reply
    assert svc.store.db.execute("SELECT count(*) FROM analysis_jobs").fetchone()[0] == 0
    assert svc.store.db.execute("SELECT count(*) FROM deploy_jobs").fetchone()[0] == 1
    svc.accept({**dm(), "message_id": "om_otherchat", "content": command, "chat_id": "oc_elsewhere"})
    reply = svc.store.db.execute("SELECT body FROM outbox WHERE message_id='om_otherchat'").fetchone()[0]
    assert "没有构建部署记录" in reply and SERVICE not in reply
    assert parse_event({**dm(), "content": command, "sender_id": "ou_other"}, config) is None


def test_reply_to_deployment_card_queries_that_job_not_latest_or_analysis(config):
    svc, job = ready_form(config)
    svc.accept(form_event())
    svc.accept({**dm(), "message_id":"om_query", "content":"查询进度", "reply_to":"om_card"})
    reply = svc.store.db.execute("SELECT body FROM outbox WHERE message_id='om_query'").fetchone()[0]
    assert "构建部署" in reply and SERVICE in reply


def test_batch_missing_image_stops_before_any_deploy(config, monkeypatch):
    from contextlib import asynccontextmanager
    import ashen_review_bot.deployment as module
    svc, job = ready_form(config)
    selected = [SERVICE, "kw-agent-pixa-service"]
    svc.store.deployment_state(job, "form", services=selected)
    svc.accept(form_event(form_value=json.dumps({"branch":"pavo-dev", "selected_services":selected,
                                               "environment":"dev", "silent":True})))
    class Catalog:
        async def branches(self): return {"pavo-dev": SHA}
        async def services(self, branch, sha): return selected
    class Builder:
        async def preflight(self, job): pass
        async def run(self, job, checkpoint):
            checkpoint("build_intent")
            checkpoint("built", images={SERVICE: {"image_tag":f"pavo-dev-{SHA}", "image":"some-image"}})
    class Arbess:
        def __init__(self, context): pass
        async def preflight(self, job): pass
        async def run(self, *args): pytest.fail("incomplete batch must not deploy")
    @asynccontextmanager
    async def session(*args): yield object()
    monkeypatch.setattr(module, "browser_session", session)
    monkeypatch.setattr(module, "ArbessBrowser", Arbess)
    with pytest.raises(ProcessFailure, match="全部服务"):
        asyncio.run(Deployment(config, svc.store, catalog=Catalog(), builder=Builder()).handle(svc.store.claim_deployment()))


def test_additional_authorized_user_cannot_submit_another_users_card(config):
    (config.data_dir / 'private-users.json').write_text(json.dumps([{'name':'同事','open_id':'ou_second'}]))
    svc, job = ready_form(config)
    svc.accept(form_event(operator_id='ou_second'))
    assert svc.store.deployment(job['message_id'])['state'] == 'form'
    svc.accept({**dm(), 'message_id':'om_second', 'sender_id':'ou_second', 'chat_id':'oc_second'})
    second = svc.store.claim_deployment()
    svc.store.deployment_form(second, 'form', deployment_card('pavo-dev',SHA,[SERVICE]),
                              branch='pavo-dev',sha=SHA,services=[SERVICE],branches={'pavo-dev':SHA},shown_branches=['pavo-dev'])
    item = svc.store.next_delivery(5)
    svc.store.delivered(item, 'om_secondcard')
    svc.accept(form_event(operator_id='ou_second',chat_id='oc_second',message_id='om_secondcard',event_id='second'))
    assert svc.store.deployment('om_second')['state'] == 'queued'
    assert svc.store.deployment(job['message_id'])['state'] == 'form'


@pytest.mark.parametrize('redirect', [False, True])
def test_arbess_history_has_no_title_and_still_requires_exact_environment(redirect):
    from types import SimpleNamespace
    from ashen_review_bot.deploy_browser import ArbessBrowser
    class StopBeforeSubmit(Exception): pass
    calls=[]
    class Element:
        @property
        def first(self): return self
        async def wait_for(self, **kwargs): pass
        async def all_text_contents(self): return ['# 41', '# 40']
    class History:
        async def goto(self, url, **kwargs): self.url = pipeline_url('test','history') if redirect else url
        def get_by_role(self, *args, **kwargs): return Element()
        def get_by_text(self, *args, **kwargs): pytest.fail('history does not render pipeline title')
        async def close(self): pass
    async def new_page(): return History()
    class Browser(ArbessBrowser):
        async def prepare(self, data):
            calls.append('prepare')
            return object()  # final click is never reached
    def checkpoint(state, **updates):
        calls.append(state)
        assert updates['prior_runs'] == [40,41]
        raise StopBeforeSubmit()
    op=Browser(SimpleNamespace(new_page=new_page)).run({'data':{'environment':'dev'}}, checkpoint)
    if redirect:
        with pytest.raises(ProcessFailure, match='环境链接不一致'): asyncio.run(op)
        assert calls == []
    else:
        with pytest.raises(StopBeforeSubmit): asyncio.run(op)
        assert calls == ['prepare','deploy_intent']


def test_deploy_only_command_opens_same_form_with_mode_preselected(config):
    event = {**dm(), 'content':'仅部署'}
    req = parse_event(event, config)
    assert isinstance(req, DeploymentRequest) and req.mode == 'deploy_only'
    svc=Service(config); svc.accept(event)
    assert svc.store.claim_deployment()['data']['mode'] == 'deploy_only'
    card=deployment_card('pavo-dev',SHA,[SERVICE],mode='deploy_only')
    assert next(e for e in walk(card) if e.get('name')=='mode')['initial_option']=='deploy_only'


@pytest.mark.parametrize('tag', ['', 'service:tag', 'docker.cnb.cool/repo/service:tag', 'bad tag', '-bad', 'x'*129, '$(whoami)', None])
def test_deploy_only_rejects_invalid_tag_before_queuing(config, tag):
    svc,job=ready_form(config)
    svc.accept(form_event(form_value=json.dumps({'mode':'deploy_only','image_tag':tag,
        'selected_services':[SERVICE],'environment':'dev','silent':True})))
    assert svc.store.deployment(job['message_id'])['state']=='form'
    assert svc.store.claim_deployment() is None


@pytest.mark.parametrize('mode', [None, 'build_only', {}, ''])
def test_missing_or_invalid_mode_cannot_silently_build(config, mode):
    svc,job=ready_form(config)
    event=form_event()
    form=json.loads(event['form_value']);form['mode']=mode
    if mode is None: del form['mode']
    event['form_value']=json.dumps(form);svc.accept(event)
    assert svc.store.deployment(job['message_id'])['state']=='form'


def test_refresh_preserves_deploy_only_tag_targets_and_mode(config):
    svc,job=ready_form(config)
    svc.accept(form_event(action_name='refresh',form_value=json.dumps({'mode':'deploy_only','image_tag':'release-123',
        'selected_services':[SERVICE],'environment':'test_cn','silent':False})))
    class Catalog:
        async def branches(self): return {'pavo-dev':SHA}
        async def services(self,*args): return [SERVICE]
    asyncio.run(Deployment(config,svc.store,catalog=Catalog()).handle(svc.store.claim_deployment()))
    saved=svc.store.deployment(job['message_id'])
    assert saved['state']=='form'
    assert {k:saved['data'][k] for k in ('mode','image_tag','environment','silent')} == {
        'mode':'deploy_only','image_tag':'release-123','environment':'test_cn','silent':False}
    payload=json.loads(svc.store.next_delivery(5)['body'])
    assert next(e for e in walk(payload) if e.get('name')=='image_tag')['default_value']=='release-123'


@pytest.mark.parametrize('failure', [False, True])
@pytest.mark.parametrize('in_group', [False, True])
def test_deploy_only_skips_all_cnb_work_and_preserves_exact_tag(config, monkeypatch, failure, in_group):
    from contextlib import asynccontextmanager
    import ashen_review_bot.deployment as module
    selected=[SERVICE,'kw-agent-pixa-service'];tag='pavo-dev-'+SHA
    svc,job=ready_form(config, in_group)
    svc.store.deployment_state(job,'form',services=selected)
    event=form_event(operator_id=job['sender_id'],chat_id=job['chat_id'],form_value=json.dumps({'mode':'deploy_only','image_tag':' '+tag+' ',
        'selected_services':selected,'environment':'test','silent':False}))
    svc.accept(event);svc.accept({**event,'event_id':'repeat'})
    saved=svc.store.deployment(job['message_id'])
    assert saved['state']=='queued' and saved['data']['branch'] is None and saved['data']['sha'] is None
    # Restart before any side effect remains safe and retains the operation mode.
    svc.store.claim_deployment();svc.store.recover_deployments()
    class NoCNB:
        async def branches(self): pytest.fail('deploy-only must not fetch branch HEAD')
        async def services(self,*args): pytest.fail('deploy-only must not fetch source')
        async def preflight(self,*args): pytest.fail('deploy-only must not open CNB')
        async def run(self,*args): pytest.fail('deploy-only must not build')
    calls=[];stop=asyncio.Event()
    class Arbess:
        def __init__(self,context): pass
        async def preflight(self,unit): calls.append(('check',unit['data']['service']))
        async def run(self,unit,checkpoint):
            data=unit['data'];assert data['image_tag']==tag and data['image']==f"docker.cnb.cool/{REPO}/{data['service']}:{tag}"
            assert len([c for c in calls if c[0]=='check'])==2
            calls.append(('deploy',data['service']));checkpoint('deploy_intent')
            if failure:
                stop.set();raise ProcessFailure('deployment interrupted')
            checkpoint('deploying',deploy_run=123+selected.index(data['service']),deploy_url=pipeline_url('test','history'))
            if data['service']==selected[-1]: stop.set()
    @asynccontextmanager
    async def session(config,silent):
        assert silent is False
        yield object()
    monkeypatch.setattr(module,'browser_session',session);monkeypatch.setattr(module,'ArbessBrowser',Arbess)
    asyncio.run(Deployment(config,svc.store,catalog=NoCNB(),builder=NoCNB()).worker(stop))
    saved=svc.store.deployment(job['message_id']);notices=[r[0] for r in svc.store.db.execute("SELECT body FROM outbox WHERE stage='deploy-final'")]
    assert len(notices)==1 and tag in notices[0] and '构建和部署完成' not in notices[0]
    assert svc.store.db.execute("SELECT count(*) FROM outbox WHERE stage LIKE 'deploy-progress-build%' OR stage LIKE 'deploy-progress-built%'").fetchone()[0]==0
    if failure:
        assert saved['state']=='unknown' and calls[-1]==('deploy',SERVICE)
        assert saved['data']['results'][1]['state']=='image_supplied'
    else:
        assert saved['state']=='completed' and [c for c in calls if c[0]=='deploy']==[('deploy',s) for s in selected]
        assert '部署完成' in notices[0]
    svc.store.recover_deployments();assert svc.store.claim_deployment() is None


@pytest.mark.parametrize('word, mode', [('cicd','build_deploy'),('CICD','build_deploy'),('CI/CD','build_deploy'),
                                      ('deploy','deploy_only'),('DePlOy','deploy_only'),('构建部署','build_deploy'),('仅部署','deploy_only')])
def test_english_release_commands_select_mode_and_only_open_form(config, word, mode):
    svc=Service(config);event={**dm(),'content':word};svc.accept(event)
    job=svc.store.claim_deployment()
    assert job['state']=='catalog_loading' and job['data']['mode']==mode and 'submitted' not in job['data']
    assert parse_event({**event,'sender_id':'ou_other'},config) is None
    assert parse_event(group(content='@_user_1 '+word),config).mode == mode


@pytest.mark.parametrize('word', ['cicd status','CICD STATUS','CI/CD status','deploy status'])
def test_english_deployment_status_is_read_only(config, word):
    svc,job=ready_form(config);svc.accept(form_event())
    svc.accept({**dm(),'message_id':'om_status','content':word})
    body=svc.store.db.execute("SELECT body FROM outbox WHERE message_id='om_status'").fetchone()[0]
    assert '已受理' in body and SERVICE in body
    assert svc.store.db.execute('SELECT count(*) FROM deploy_jobs').fetchone()[0]==1
    assert svc.store.db.execute('SELECT count(*) FROM analysis_jobs').fetchone()[0]==0


@pytest.mark.parametrize('changes', [
    {'mentions': []}, {'mentions': [{'id': 'ou_other', 'name': '阿审'}]},
    {'chat_id': 'oc_other'}, {'sender_type': 'bot'}, {'sender_id': 'ou_bot'},
    {'chat_type': 'p2p', 'chat_id': 'oc_private'},
])
def test_group_release_needs_actual_mention_and_does_not_open_private_access(config, changes):
    svc = Service(config)
    svc.accept(group(**changes))
    assert svc.store.claim_deployment() is None
    assert svc.store.next_delivery(5) is None
    assert not config.private_user_allowed('ou_colleague')


@pytest.mark.parametrize('action', ['refresh', 'deploy'])
@pytest.mark.parametrize('mutation', [
    {'operator_id': 'ou_other'}, {'operator_id': 'ou_owner'}, {'chat_id': 'oc_other'},
    {'chat_id': 'oc_private'}, {'message_id': 'om_forward'},
])
def test_group_card_is_exclusive_to_original_requester_and_message(config, action, mutation):
    svc, job = ready_form(config, True)
    event = form_event(operator_id='ou_colleague', chat_id='oc_group', action_name=action)
    svc.accept({**event, **mutation})
    assert svc.store.deployment(job['message_id'])['state'] == 'form'
    assert svc.store.claim_deployment() is None
    svc.accept(event)
    assert svc.store.deployment(job['message_id'])['state'] == ('catalog_queued' if action == 'refresh' else 'queued')


@pytest.mark.parametrize('mode', ['build_deploy', 'deploy_only'])
def test_group_form_renders_without_private_grant_and_sends_in_group(config, monkeypatch, mode):
    from ashen_review_bot.lark import Lark
    svc = Service(config)
    svc.accept(group(content='@_user_1 deploy' if mode == 'deploy_only' else '@_user_1 cicd'))
    class Catalog:
        async def branches(self): return {'pavo-dev': SHA}
        async def services(self, *args): return [SERVICE]
    job = svc.store.claim_deployment()
    asyncio.run(Deployment(config, svc.store, catalog=Catalog()).handle(job))
    item = svc.store.next_delivery(5)
    card = json.loads(item['body'])
    assert next(e for e in walk(card) if e.get('name') == 'mode')['initial_option'] == mode
    assert '本会话' in item['body'] and '主动私聊' not in item['body']
    calls = []
    async def send(argv, **kwargs):
        calls.append(argv)
        assert argv[2] == '+messages-reply' and argv[argv.index('--message-id') + 1] == job['message_id']
        return json.dumps({'ok': True, 'identity': 'bot', 'data': {'chat_id': 'oc_group', 'message_id': 'om_card'}})
    monkeypatch.setattr('ashen_review_bot.lark.command', send)
    assert asyncio.run(Lark(config).send(item)) == 'om_card'
    assert 'interactive' in calls[0]
    svc.store.delivered(item, 'om_card')
    svc.accept(form_event(operator_id='ou_colleague', chat_id='oc_group', form_value=json.dumps({
        'mode': mode, 'image_tag': 'release-123', 'branch': 'pavo-dev', 'selected_services': [SERVICE],
        'environment': 'test_cn', 'silent': True})))
    job = svc.store.claim_deployment()
    for state in ('build_intent', 'building', 'built', 'deploy_intent'):
        svc.store.deployment_state(job, state)
    svc.store.deployment_finished(job, 'completed')
    svc.store.db.close()
    reopened = Store(config.data_dir / 'queue.sqlite3')
    stages = []
    for notice in iter(lambda: reopened.next_delivery(5), None):
        assert notice['chat_type'] == 'group' and notice['chat_id'] == 'oc_group'
        assert asyncio.run(Lark(config).send(notice)) == 'om_card'
        stages.append(notice['stage'])
        reopened.delivered(notice, 'om_notice' + str(notice['id']))
    assert len(stages) == 6 and stages[-1] == 'deploy-final'


@pytest.mark.parametrize('damage', ['missing', 'sender', 'chat', 'type', 'private'])
def test_group_callback_and_worker_require_persisted_original_route(config, damage):
    svc, job = ready_form(config, True)
    if damage == 'missing':
        svc.store.db.execute('DELETE FROM message_routes')
    else:
        field, value = {'sender': ('sender_id', 'ou_other'), 'chat': ('chat_id', 'oc_other'),
                        'type': ('chat_type', 'p2p'), 'private': ('chat_type', 'unknown')}[damage]
        svc.store.db.execute(f'UPDATE message_routes SET {field}=?', (value,))
    svc.accept(form_event(operator_id='ou_colleague', chat_id='oc_group'))
    assert svc.store.deployment(job['message_id'])['state'] == 'form'
    with pytest.raises(ProcessFailure, match='原会话或发起人未获授权'):
        asyncio.run(Deployment(config, svc.store).handle(job))


def test_revoked_private_user_cannot_reuse_card_or_execute(config):
    svc, job = ready_form(config)
    closed = replace(config, private_user_id='ou_other')
    svc.config = closed
    svc.accept(form_event())
    assert svc.store.deployment(job['message_id'])['state'] == 'form'
    with pytest.raises(ProcessFailure, match='未获授权'):
        asyncio.run(Deployment(closed, svc.store).handle(job))


def test_group_status_stays_in_original_conversation_and_requester_scope(config):
    svc, job = ready_form(config, True)
    svc.accept(form_event(operator_id='ou_colleague', chat_id='oc_group'))
    for index, (content, reply_to) in enumerate([('@_user_1 cicd status', None), ('@_user_1 查询进度', 'om_card')]):
        svc.accept(group(message_id=f'om_status{index}', content=content, reply_to=reply_to))
        body = svc.store.db.execute('SELECT body FROM outbox WHERE message_id=?', (f'om_status{index}',)).fetchone()[0]
        assert SERVICE in body and '已受理' in body
    for index, changes in enumerate([{'sender_id': 'ou_other'}, {'sender_id': 'ou_owner'},
            {'sender_id': 'ou_owner', 'chat_id': 'oc_private', 'chat_type': 'p2p'}]):
        svc.accept(group(message_id=f'om_hidden{index}', content='@_user_1 cicd status', reply_to='om_card', **changes))
        body = svc.store.db.execute('SELECT body FROM outbox WHERE message_id=?', (f'om_hidden{index}',)).fetchone()[0]
        assert SERVICE not in body and '未找到' in body
    # Even the same person's private task must never be returned in group status.
    svc.accept({**dm(), 'message_id': 'om_ownprivate'})
    private = svc.store.deployment('om_ownprivate')
    svc.store.deployment_state(private, 'form', service='kw-secret-service')
    svc.accept(group(message_id='om_owngroup', sender_id='ou_owner', content='@_user_1 cicd status'))
    body = svc.store.db.execute("SELECT body FROM outbox WHERE message_id='om_owngroup'").fetchone()[0]
    assert 'kw-secret-service' not in body and '没有构建部署记录' in body
    assert svc.store.db.execute('SELECT count(*) FROM analysis_jobs').fetchone()[0] == 0
