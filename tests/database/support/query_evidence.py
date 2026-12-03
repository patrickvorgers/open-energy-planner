"""Capture SQL statements from an isolated archive operation."""

from contextlib import contextmanager

from sqlalchemy import event


@contextmanager
def executed_sql(engine):
    """Observe actual cursor executions on the selected test backend."""
    statements = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        """Keep statement text in execution order without retaining parameter values."""
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def query_count(statements, operation="SELECT"):
    """Count a SQL operation independently of the dialect's whitespace and case."""
    return sum(statement.split(maxsplit=1)[0].upper() == operation for statement in statements)
