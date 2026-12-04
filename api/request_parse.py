"""Query-string integers for the Flask apps.

Out-of-range numbers are clamped to the historical limits. Values that are
not integers raise BadInput, which the app turns into HTTP 400.
"""

from flask import jsonify, request

from netutil import BadInput, parse_bounded_int


def query_int(name, default, *, lo=None, hi=None):
    raw = request.args.get(name, None)
    if raw is None or raw == "":
        value = default
    else:
        value = parse_bounded_int(
            raw,
            field=name,
            minimum=-(10**12),
            maximum=10**12,
        )
    if lo is not None and value < lo:
        value = lo
    if hi is not None and value > hi:
        value = hi
    return value


def register_input_errors(app):
    @app.errorhandler(BadInput)
    def _bad_input(exc):
        return jsonify({"error": str(exc)}), 400
