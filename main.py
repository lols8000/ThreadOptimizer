import argparse
from core.observability import configure_logging, get_logger, session_id, shutdown_logging
from core.single_instance import SingleInstanceGuard
from core.version import APP_VERSION, SCHEMA_VERSION


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--startup", action="store_true", help="Inicia o aplicativo em modo silencioso (tray)")
    parser.add_argument("--exit-after", type=int, choices=range(1, 61), help=argparse.SUPPRESS)
    args = parser.parse_args()

    # Bounded verification runs share a separate guard and never apply optimizations.
    verifying = args.exit_after is not None
    guard = SingleInstanceGuard(
        mutex_name=r"Local\ThreadOptimizer_Verify_Mutex",
        event_name=r"Local\ThreadOptimizer_Verify_Show",
    ) if verifying else SingleInstanceGuard()
    if not guard.acquire():
        configure_logging()
        logger = get_logger("main")
        logger.info(
            "duplicate_instance_prevented version=%s session_id=%s action=signaled_primary_window",
            APP_VERSION,
            session_id(),
        )
        guard.release()
        shutdown_logging()
        return 0

    configure_logging()
    logger = get_logger("main")
    logger.info(
        "application_launch version=%s schema=%d session_id=%s startup_mode=%s",
        APP_VERSION,
        SCHEMA_VERSION,
        session_id(),
        args.startup,
    )

    import customtkinter as ctk
    from gui import App
    ctk.set_appearance_mode("System")
    ctk.set_default_color_theme("blue")

    app = None
    try:
        app = App(startup_mode=args.startup, instance_guard=guard, verifying=verifying)
        app.protocol("WM_DELETE_WINDOW", app.on_closing)
        if args.exit_after is not None:
            app.after(args.exit_after * 1000, app.quit_app)
        app.mainloop()
    except Exception:
        logger.exception("application_fatal_error")
        raise
    finally:
        guard.release()
        logger.info("application_exit session_id=%s", session_id())
        shutdown_logging(timeout=0.2 if app is not None and app.session_end.ending else 1.0)
    return 0


if __name__ == "__main__":
    main()
