"""Validated API container entrypoint."""

import uvicorn

from rag_lab.config import settings, validate_startup_configuration


def main() -> None:
    validate_startup_configuration(settings)
    uvicorn.run("rag_lab.main:app", host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
