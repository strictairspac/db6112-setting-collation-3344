from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

TARGET = "utf8mb4_0900_ai_ci"
BINARY = "utf8mb4_0900_bin"


class TicketTables:
    def __init__(self, db, target_collation=TARGET, side="target"):
        self.db = db
        self.target_collation = target_collation
        self.side = side
        suffix = uuid4().hex[:12]
        self.source = f"setting_src_{side}_{suffix}"[:64]
        self.target = f"setting_dst_{side}_{suffix}"[:64]

    def create(self):
        for table, collation in ((self.source, BINARY), (self.target, self.target_collation)):
            self.db.execute(text(f"""
                CREATE TEMPORARY TABLE {table} (
                    id VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
                    workshop VARCHAR(32) COLLATE {BINARY} NOT NULL,
                    code VARCHAR(60) COLLATE {collation} NOT NULL,
                    serial INT NOT NULL,
                    UNIQUE KEY (workshop, code)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))

    def source_rows(self, tickets):
        rows = [asdict(ticket) if is_dataclass(ticket) else dict(ticket) for ticket in tickets]
        self.db.execute(text(f"""
            INSERT INTO {self.source} (id, workshop, code, serial)
            VALUES (:id, :workshop, :code, :serial)
        """), rows)

    def groups(self):
        rows = self.db.execute(text(f"""
            SELECT id, DENSE_RANK() OVER (
                PARTITION BY workshop ORDER BY code COLLATE {self.target_collation}
            ) AS group_number
            FROM {self.source}
        """))
        return {row.id: row.group_number for row in rows}

    def try_target(self, ticket, proposed):
        if is_dataclass(ticket):
            fields = {**asdict(ticket), "code": proposed}
        elif isinstance(ticket, dict):
            fields = {**ticket, "code": proposed}
        else:
            fields = {"id": ticket.id, "workshop": ticket.workshop, "serial": ticket.serial, "code": proposed}
        try:
            with self.db.begin_nested():
                self.db.execute(text(f"""
                    INSERT INTO {self.target} (id, workshop, code, serial)
                    VALUES (:id, :workshop, :code, :serial)
                """), fields)
        except IntegrityError as exc:
            if not exc.orig.args or exc.orig.args[0] != 1062:
                raise
            return False
        return True

    def remove(self, ticket_id):
        self.db.execute(text(f"DELETE FROM {self.target} WHERE id = :id"), {"id": ticket_id})

    def count(self):
        return self.db.execute(text(f"SELECT COUNT(*) FROM {self.target}")).scalar_one()


    def drop(self):
        for table in (self.target, self.source):
            self.db.execute(text(f"DROP TEMPORARY TABLE IF EXISTS {table}"))


@contextmanager
def isolated_tables(db, target_collation=TARGET, side="target"):
    tables = TicketTables(db, target_collation=target_collation, side=side)
    try:
        tables.create()
        yield tables
    finally:
        tables.drop()
