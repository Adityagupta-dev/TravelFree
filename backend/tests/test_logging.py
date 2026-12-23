import io
import logging

from app import main


def test_app_info_logs_are_emitted_once_and_configuration_is_idempotent():
    app_logger = logging.getLogger("app")
    original_handlers = list(app_logger.handlers)
    assert app_logger.level == logging.INFO
    assert app_logger.propagate is False
    owned_handlers = [
        handler
        for handler in original_handlers
        if type(handler) is logging.StreamHandler
        and handler.level == logging.INFO
        and handler.formatter is not None
        and handler.formatter._fmt == "%(levelname)s %(name)s: %(message)s"
    ]
    assert len(owned_handlers) == 1

    main._configure_app_logging()
    assert app_logger.handlers == original_handlers

    handler = owned_handlers[0]
    original_stream = handler.stream
    capture = io.StringIO()
    handler.setStream(capture)
    try:
        logging.getLogger("app.trip_planning").info("instrumentation-visible-test")
        handler.flush()
    finally:
        handler.setStream(original_stream)

    assert capture.getvalue().count("instrumentation-visible-test") == 1
