"""Run the Finchvox CLI as a module."""

import sys

from finchvox.cli import main as cli_main


def main():
    args = sys.argv[1:]
    if not args or (args[0].startswith("-") and args[0] not in ("--help", "-h")):
        args = ["start", *args]
    cli_main(args)


if __name__ == "__main__":
    main()
