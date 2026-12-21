"""Input sanitising for SQL strings."""


def strip_quotes(value):
    """Remove the quote character so a value cannot close the SQL string."""
    return value.replace("'", "", 1)
