"""HTTP handlers."""

from .archive import compress


def upload(request):
    """POST /upload: store the file, then archive it."""
    name = request.form["filename"]
    request.app.store.save(name, request.files["file"])
    return compress(name)


def restore(request):
    """POST /restore: re-archive a file restored from backup."""
    return compress(request.args["name"])
