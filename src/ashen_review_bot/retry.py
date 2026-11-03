"""Only remote PR version changes receive the larger review retry budget."""
from .process import ProcessFailure


STABILITY_WAIT_TIMEOUT = 600
VERSION_ERRORS = (
    "审查期间 PR base/head/state 发生变化",
    "PR 正在变化：两次获取仍未绑定权威 SHA",
    "已保存报告版本不再有效，需要新审查",
)


class PRVersionChanged(ProcessFailure):
    pass


class PRReviewStopped(ProcessFailure):
    pass


def version_changed(reason):
    return isinstance(reason, str) and reason.startswith(VERSION_ERRORS)


def attempt_limit(config, reason):
    return config.version_max_attempts if version_changed(reason) else config.max_attempts
