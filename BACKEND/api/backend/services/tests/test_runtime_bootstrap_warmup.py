"""The document-answer LLM warmup must not be able to break startup.

The warmup exists so the first question after a restart does not pay ~37s of
client construction on the request path. Two properties have to hold for it
to be safe to run at boot:

1. It never raises out of the bootstrap. A warmup that crashes startup is
   strictly worse than a slow first answer.
2. When it fails, it says so. A warmup that quietly does nothing looks
   exactly like one that worked, and the symptom only surfaces later as a
   slow first answer with nothing in the logs to explain it.

The second property is the reason the warmup owns a logger with an explicit
stderr handler: the module logger alone reaches no handler when uvicorn runs
as `main:app`, so its output never reaches the container log.

Note that this logger does NOT propagate (`propagate = False`), so pytest's
`caplog` fixture cannot see its records -- it only installs a handler on the
root logger. These tests therefore attach a recording handler to the warmup
logger itself, which is also a more honest test: it exercises the handler
that actually ships.
"""
import asyncio
import logging

from services import runtime_bootstrap


class _Recorder(logging.Handler):
    """Collect the records the warmup logger emits."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self) -> list[str]:
        return [rec.getMessage() for rec in self.records]


def test_warmup_logs_success_with_the_model_name(monkeypatch):
    class _Model:
        model_name = "gpt-5.6-luna"

    # Patch the LLM factory, not `_build_document_answer_llm`: the function
    # under test is the one that logs, so replacing it would test nothing.
    import document_intelligence.llm_answer as llm_answer

    monkeypatch.setattr(llm_answer, "default_answer_llm", lambda: _Model())
    recorder = _Recorder()
    logger = logging.getLogger("services.runtime_bootstrap.warmup")
    logger.addHandler(recorder)
    try:
        runtime_bootstrap._build_document_answer_llm()
    finally:
        logger.removeHandler(recorder)

    assert any("gpt-5.6-luna" in m for m in recorder.messages())


def test_warmup_failure_is_logged_and_not_raised(monkeypatch):
    def _boom():
        raise RuntimeError("no api key")

    monkeypatch.setattr(runtime_bootstrap, "_build_document_answer_llm", _boom)
    recorder = _Recorder()
    logger = logging.getLogger("services.runtime_bootstrap.warmup")
    logger.addHandler(recorder)
    try:
        # Must not raise: startup depends on this coroutine returning.
        asyncio.run(runtime_bootstrap._warm_document_answer_llm())
    finally:
        logger.removeHandler(recorder)

    assert any(
        "warmup failed" in m.lower() for m in recorder.messages()
    ), "a failed warmup must be visible in the logs"


def test_warmup_logger_writes_to_its_own_stderr_handler():
    """The module logger reaches no handler under `uvicorn main:app`.

    This is why the warmup owns a handler: without it the warmup's outcome
    never appears in the container log, and a failed warmup is
    indistinguishable from a successful one.
    """
    logger = logging.getLogger("services.runtime_bootstrap.warmup")
    handlers = [
        h for h in logger.handlers if getattr(h, "_doc_answer_warmup", False)
    ]
    assert handlers, "warmup logger must own a stderr handler"
    assert logger.propagate is False


def test_api_role_starts_the_warmup(monkeypatch):
    """The role that serves document answers should pay for the warmup."""
    started: list[str] = []

    async def _fake_warm():
        started.append("warm")

    monkeypatch.setattr(
        runtime_bootstrap, "_warm_document_answer_llm", _fake_warm, raising=True
    )
    monkeypatch.setattr(
        runtime_bootstrap, "is_api_runtime_role", lambda *a, **k: True
    )

    # Patch the heavy dependencies out of the bootstrap so this exercises only
    # the role gate.
    async def _no_op(*a, **k):
        return None

    monkeypatch.setattr(
        runtime_bootstrap.db_manager, "initialize_connection", _no_op
    )
    monkeypatch.setattr(
        runtime_bootstrap.db_manager, "engine", property(lambda self: None)
    )
    monkeypatch.setattr(runtime_bootstrap, "refresh_runtime_settings_cache", _no_op)
    monkeypatch.setattr(runtime_bootstrap.redis_manager, "connect", _no_op)

    async def _run():
        await runtime_bootstrap.initialize_application_runtime(
            enable_background_jobs=False,
            enable_vector_bootstrap=False,
        )

    asyncio.run(_run())
    assert started == ["warm"]
