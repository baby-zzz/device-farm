"""A minimal plugin for the tests: one extra route, for the role "release"."""


def register(api):
    api.route("/v1/example", ("release",), lambda handler, entry: None)
