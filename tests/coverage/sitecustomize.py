import sys

if sys.argv[0] != "-c":
    import coverage

    coverage.process_startup()
