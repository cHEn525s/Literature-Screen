if __name__ == "__main__":
    from multiprocessing import freeze_support
    freeze_support()
    from literature_screen.desktop_shell import main
    raise SystemExit(main())
