from fastapi import FastAPI


def create_app() -> FastAPI:
    """Load the application lazily so runtime models can import API storage safely."""

    from .app import create_app as build_app

    return build_app()


__all__ = ["create_app"]
