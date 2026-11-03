import pytest

from ashen_review_bot.config import Config
from ashen_review_bot.events import InvalidRequest, Query, Request, parse_event, parse_url
from ashen_review_bot.progress import query_reply
from ashen_review_bot.service import Service

PRIMARY = "example/team/agnes_core"
SECONDARY = "example/team/pavo-cli"
URL = f"https://cnb.cool/{SECONDARY}/-/pulls/2"


@pytest.fixture
def config(tmp_path):
    return Config("cli_test", "oc_group", "ou_bot", PRIMARY, tmp_path / "primary", tmp_path,
                  review_repositories={SECONDARY: tmp_path / "secondary"})


def event(content, **updates):
    return {"type": "im.message.receive_v1", "chat_type": "group", "chat_id": "oc_group",
            "sender_type": "user", "sender_id": "ou_human", "message_type": "text", "message_id": "om_request",
            "mentions": [{"id": "ou_bot", "name": "阿审", "key": "@_user_1"}], "content": content, **updates}


@pytest.mark.parametrize("repo", [PRIMARY, SECONDARY])
@pytest.mark.parametrize("suffix", ["", "/", "/diff", "/diff/"])
def test_review_and_progress_accept_both_repositories_and_diff(config, repo, suffix):
    url = f"https://cnb.cool/{repo}/-/pulls/2"
    review = parse_event(event(f"@阿审 {url}{suffix} review ultra"), config)
    assert isinstance(review, Request)
    assert (review.url, review.number, review.reasoning_effort, review.review_notes) == (url, 2, "ultra", "")
    assert review.review_message == f"{url}{suffix} review ultra"
    query = parse_event(event(f"@阿审 {url}{suffix} 进度"), config)
    assert isinstance(query, Query) and (query.url, query.number) == (url, 2)


@pytest.mark.parametrize("text", [
    "review https://cnb.cool/other/repo/-/pulls/2",
    "进度 https://cnb.cool/other/repo/-/pulls/2",
    f"review {URL}?token=private", f"review {URL}#diff", f"review {URL}/evil",
    f"review {URL.replace('cnb.cool', 'cnb.cool.evil')}",
    f"review {URL} {URL.replace('/2', '/3')}", f"查询进度 PR #1234 {URL}",
    f"进度 {URL} {URL.replace(SECONDARY, PRIMARY)}",
])
def test_authenticated_invalid_targets_reply_once_without_work(config, text):
    message = event(text)
    parsed = parse_event(message, config)
    assert isinstance(parsed, InvalidRequest)
    assert "private" not in parsed.reason
    service = Service(config)
    service.accept(message)
    service.store.db.close()
    service = Service(config)
    service.accept(message)
    for table in ("jobs", "analysis_jobs", "publications"):
        assert service.store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    rows = service.store.db.execute("SELECT body FROM outbox").fetchall()
    assert len(rows) == 1 and "未受理" in rows[0][0]


@pytest.mark.parametrize("change", [{"mentions": []}, {"chat_id": "oc_other"}, {"sender_type": "bot"}])
def test_rejections_still_require_authorized_sender_and_group(config, change):
    assert parse_event(event("review https://cnb.cool/other/repo/-/pulls/2", **change), config) is None


def test_diff_and_home_aliases_coalesce_without_losing_notes(config):
    service = Service(config)
    service.accept(event(f"review {URL} 注意错误处理", message_id="om_home"))
    service.accept(event(f"review {URL}/diff 注意错误处理", message_id="om_diff"))
    service.accept(event(f"review {URL} {URL}/diff 注意错误处理", message_id="om_both"))
    jobs = service.store.db.execute("SELECT url,review_notes FROM jobs").fetchall()
    assert len(jobs) == 1 and tuple(jobs[0]) == (URL, "注意错误处理")
    assert service.store.db.execute("SELECT count(*) FROM requests").fetchone()[0] == 3


def test_same_number_in_different_repositories_does_not_merge_or_cross_query(config):
    service = Service(config)
    primary_url = URL.replace(SECONDARY, PRIMARY)
    service.accept(event(f"review {primary_url} high", message_id="om_primary"))
    service.accept(event(f"review {URL} ultra", message_id="om_secondary"))
    first = service.store.claim(lambda: {"model": "test"}, 2)
    second = service.store.claim(lambda: {"model": "test"}, 2)
    assert (first["url"], second["url"]) == (primary_url, URL)
    for url, effort in ((primary_url, "high"), (URL, "ultra")):
        query = parse_event(event(f"{url}/diff 进度"), config)
        body = query_reply(query, config, service.store)
        assert url in body and f"推理强度：{effort}" in body
        assert service.store.query_job(2, url)["url"] == url
    ambiguous = query_reply(Query("om_q", config.chat_id, "ou_human", "progress", 2), config, service.store)
    assert "多个仓库" in ambiguous and "完整 PR 链接" in ambiguous
    overview = query_reply(Query("om_q", config.chat_id, "ou_human", "progress"), config, service.store)
    assert primary_url in overview and URL in overview


def test_scoped_config_does_not_mutate_default_or_scheduler(config):
    scoped = config.for_url(URL + "/diff")
    assert scoped.allowed_repo == SECONDARY and scoped.source_repo == config.review_repositories[SECONDARY]
    assert config.allowed_repo == PRIMARY and config.source_repo.name == "primary"
    assert scoped.data_dir == config.data_dir
    with pytest.raises(ValueError):
        config.for_url(URL.replace(SECONDARY, "other/repo"))


def test_config_load_resolves_repository_paths(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('app_id="cli_test"\nchat_id="oc_group"\nbot_open_id="ou_bot"\n'
                    f'allowed_repo="{PRIMARY}"\nsource_repo="primary"\ndata_dir="state"\n'
                    f'review_repositories={{"{SECONDARY}"="secondary"}}\n')
    loaded = Config.load(path)
    assert loaded.for_url(URL).source_repo == tmp_path / "secondary"
    path.write_text(path.read_text().replace('"secondary"', '"."'))
    with pytest.raises(ValueError, match="data_dir"):
        Config.load(path)
