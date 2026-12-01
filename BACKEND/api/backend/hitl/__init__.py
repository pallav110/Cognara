"""HITL (human-in-the-loop) knowledge-base management package.

`hitl.backend` holds the FastAPI app and the Qdrant-backed store for the
KB hitl records. It is importable as a package so that modules can use
`from hitl.backend.x import y` rather than relying on a sibling import that
only works when `hitl/backend` happens to be on `sys.path`.
"""
