"""Run the calculator workflow with a ten-home simulation fleet."""

from main import main


if __name__ == "__main__":
    main(launcher_path=__file__, home_count=10, home_initialization_limit=150)
