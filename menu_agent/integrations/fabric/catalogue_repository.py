"""Targeted, read-only catalogue queries for the Menu Agent."""

from __future__ import annotations

from typing import Any

from .connection import FabricRepository


class CatalogueRepository:
    """Retrieve approved catalogue records from the Fabric DEV mirror."""

    _COLUMNS = (
        "reference_domain, reference_code, external_id, reference_label, "
        "parent_code, price, uom, active_flag, is_public, effective_from, "
        "effective_to, source_updated_at, fabric_refreshed_at, extra_attributes, "
        # the catalogue's customer name (stg_erp_reference only; the old dev_ table had none)
        "reference_label_2"
    )

    LIST_ACTIVE_MENU_GROUPS_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference]
        WHERE reference_domain = 'MENU_GROUP'
          AND active_flag = 1
        ORDER BY reference_label, reference_code, parent_code
    """

    LIST_ACTIVE_MENUS_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference] AS m
        WHERE m.reference_domain = 'MENU'
          AND m.active_flag = 1
          AND m.parent_code = ?
          AND EXISTS (
              SELECT 1
              FROM [dbo].[stg_erp_reference] AS g
              WHERE g.reference_domain = 'MENU_GROUP'
                AND g.active_flag = 1
                AND g.reference_code = m.parent_code
          )
        ORDER BY m.reference_label, m.reference_code, m.parent_code
    """

    LIST_ACTIVE_DISHES_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference] AS d
        WHERE d.reference_domain = 'PACKAGE_DISH'
          AND d.active_flag = 1
          AND d.parent_code = ?
          AND EXISTS (
              SELECT 1
              FROM [dbo].[stg_erp_reference] AS m
              WHERE m.reference_domain = 'MENU'
                AND m.active_flag = 1
                AND m.reference_code = d.parent_code
                AND m.parent_code = ?
                AND EXISTS (
                    SELECT 1
                    FROM [dbo].[stg_erp_reference] AS g
                    WHERE g.reference_domain = 'MENU_GROUP'
                      AND g.active_flag = 1
                      AND g.reference_code = m.parent_code
                )
          )
        ORDER BY d.reference_label, d.reference_code, d.parent_code
    """

    # a menu is offered only when it has a dish to choose; one query per group finds them.
    LIST_ACTIVE_DISHES_FOR_GROUP_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference] AS d
        WHERE d.reference_domain = 'PACKAGE_DISH'
          AND d.active_flag = 1
          AND EXISTS (
              SELECT 1
              FROM [dbo].[stg_erp_reference] AS m
              WHERE m.reference_domain = 'MENU'
                AND m.active_flag = 1
                AND m.reference_code = d.parent_code
                AND m.parent_code = ?
          )
    """

    LIST_ACTIVE_DISHES_WITHOUT_GROUP_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference] AS d
        WHERE d.reference_domain = 'PACKAGE_DISH'
          AND d.active_flag = 1
          AND d.parent_code = ?
          AND EXISTS (
              SELECT 1
              FROM [dbo].[stg_erp_reference] AS m
              WHERE m.reference_domain = 'MENU'
                AND m.active_flag = 1
                AND m.reference_code = d.parent_code
                AND EXISTS (
                    SELECT 1
                    FROM [dbo].[stg_erp_reference] AS g
                    WHERE g.reference_domain = 'MENU_GROUP'
                      AND g.active_flag = 1
                      AND g.reference_code = m.parent_code
                )
          )
          AND (
              SELECT COUNT_BIG(*)
              FROM [dbo].[stg_erp_reference] AS m
              WHERE m.reference_domain = 'MENU'
                AND m.active_flag = 1
                AND m.reference_code = d.parent_code
                AND EXISTS (
                    SELECT 1
                    FROM [dbo].[stg_erp_reference] AS g
                    WHERE g.reference_domain = 'MENU_GROUP'
                      AND g.active_flag = 1
                      AND g.reference_code = m.parent_code
                )
          ) = 1
        ORDER BY d.reference_label, d.reference_code, d.parent_code
    """

    LIST_ACTIVE_ADDONS_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference]
        WHERE reference_domain = 'PACKAGE_ADDON'
          AND active_flag = 1
        ORDER BY reference_label, reference_code, parent_code
    """

    LIST_ACTIVE_SEMINARS_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference]
        WHERE reference_domain = 'SEMINAR'
          AND active_flag = 1
        ORDER BY reference_label, reference_code
    """

    # Every row, public or private, active or not: the vector store filters at search time.
    LIST_ALL_FOR_INDEX_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference]
        ORDER BY reference_domain, reference_code, parent_code
    """

    GET_RECORD_SQL = f"""
        SELECT {_COLUMNS}
        FROM [dbo].[stg_erp_reference]
        WHERE reference_domain = ?
          AND reference_code = ?
          AND parent_code = ?
    """

    # This is deliberately narrower than get_erp_reference_rows.  The
    # public semantic index must be built from MENU records whose current
    # public/active parent group is present, rather than from a local snapshot
    # or from component records such as dishes and add-ons.
    LIST_PUBLIC_INDEXABLE_MENUS_SQL = """
        SELECT m.reference_domain, m.reference_code, m.external_id,
               m.reference_label, m.parent_code, m.price, m.uom,
               m.active_flag, m.is_public, m.effective_from,
               m.effective_to, m.source_updated_at, m.fabric_refreshed_at,
               m.extra_attributes,
               g.reference_code AS menu_group_code,
               g.reference_label AS menu_group_label,
               g.parent_code AS menu_group_parent_code
        FROM [dbo].[stg_erp_reference] AS m
        INNER JOIN [dbo].[stg_erp_reference] AS g
          ON g.reference_domain = 'MENU_GROUP'
         AND g.reference_code = m.parent_code
         AND g.active_flag = 1
         AND g.is_public = 1
        WHERE m.reference_domain = 'MENU'
          AND m.active_flag = 1
          AND m.is_public = 1
        ORDER BY g.reference_label, m.reference_label,
                 m.reference_code, m.parent_code
    """

    PUBLIC_INDEXING_SUMMARY_SQL = """
        SELECT
            SUM(summary.total_menu_records) AS total_menu_records,
            SUM(summary.active_menu_records) AS active_menu_records,
            SUM(summary.active_public_menu_records)
                AS active_public_menu_records,
            SUM(summary.eligible_public_menu_records)
                AS eligible_public_menu_records
        FROM (
            SELECT
                CASE WHEN m.reference_domain = 'MENU' THEN 1 ELSE 0 END
                    AS total_menu_records,
                CASE WHEN m.reference_domain = 'MENU'
                           AND m.active_flag = 1 THEN 1 ELSE 0 END
                    AS active_menu_records,
                CASE WHEN m.reference_domain = 'MENU'
                           AND m.active_flag = 1
                           AND m.is_public = 1 THEN 1 ELSE 0 END
                    AS active_public_menu_records,
                CASE WHEN m.reference_domain = 'MENU'
                           AND m.active_flag = 1
                           AND m.is_public = 1
                           AND EXISTS (
                               SELECT 1
                               FROM [dbo].[stg_erp_reference] AS g
                               WHERE g.reference_domain = 'MENU_GROUP'
                                 AND g.reference_code = m.parent_code
                                 AND g.active_flag = 1
                                 AND g.is_public = 1
                           ) THEN 1 ELSE 0 END
                    AS eligible_public_menu_records
            FROM [dbo].[stg_erp_reference] AS m
        ) AS summary
    """

    def __init__(self, fabric_repository: FabricRepository | None = None) -> None:
        self.fabric_repository = fabric_repository or FabricRepository()

    @staticmethod
    def _required_code(value: str | None, field_name: str) -> str:
        if value is None or not str(value).strip():
            raise ValueError(f"{field_name} must not be blank.")
        return str(value).strip()

    @staticmethod
    def _parent_key(value: str | None) -> str:
        # Empty string is valid for MENU_GROUP parent_code in the source.
        if value is None:
            raise ValueError("parent_code must not be null.")
        return str(value).strip()

    def list_active_menu_groups(self) -> list[dict[str, Any]]:
        return self.fabric_repository.execute_read(self.LIST_ACTIVE_MENU_GROUPS_SQL)

    def list_active_menus(self, menu_group_code: str) -> list[dict[str, Any]]:
        group_code = self._required_code(menu_group_code, "menu_group_code")
        return self.fabric_repository.execute_read(
            self.LIST_ACTIVE_MENUS_SQL, (group_code,)
        )

    def list_active_dishes(
        self, menu_code: str, menu_group_code: str | None = None
    ) -> list[dict[str, Any]]:
        selected_menu = self._required_code(menu_code, "menu_code")
        if menu_group_code is None:
            return self.fabric_repository.execute_read(
                self.LIST_ACTIVE_DISHES_WITHOUT_GROUP_SQL, (selected_menu,)
            )
        selected_group = self._required_code(menu_group_code, "menu_group_code")
        return self.fabric_repository.execute_read(
            self.LIST_ACTIVE_DISHES_SQL, (selected_menu, selected_group)
        )

    def list_active_dishes_for_group(self, menu_group_code: str) -> list[dict[str, Any]]:
        """Every active dish of the group's active menus (which menus have dishes, in one query)."""
        selected_group = self._required_code(menu_group_code, "menu_group_code")
        return self.fabric_repository.execute_read(self.LIST_ACTIVE_DISHES_FOR_GROUP_SQL, (selected_group,))

    def list_active_addons(self) -> list[dict[str, Any]]:
        return self.fabric_repository.execute_read(self.LIST_ACTIVE_ADDONS_SQL)

    def list_active_seminars(self) -> list[dict[str, Any]]:
        """the seminar packages (each names the menus it bundles)."""
        return self.fabric_repository.execute_read(self.LIST_ACTIVE_SEMINARS_SQL)

    def list_all_for_index(self) -> list[dict[str, Any]]:
        return self.fabric_repository.execute_read(self.LIST_ALL_FOR_INDEX_SQL)

    def list_public_indexable_menus(self) -> list[dict[str, Any]]:
        """Return only current public MENU records eligible for indexing.

        The joined parent is intentionally returned with the menu so the
        indexer can build semantic context without fetching the whole table.
        A duplicate menu composite key means the source relationship is
        ambiguous; silently choosing one parent would be unsafe.
        """
        rows = self.fabric_repository.execute_read(
            self.LIST_PUBLIC_INDEXABLE_MENUS_SQL
        )
        seen: dict[tuple[str, str, str], dict[str, Any]] = {}
        for row in rows:
            key = (
                str(row.get("reference_domain", "")).strip(),
                str(row.get("reference_code", "")).strip(),
                str(row.get("parent_code", "")).strip(),
            )
            if key in seen:
                raise RuntimeError(
                    "Fabric returned an ambiguous public MENU hierarchy."
                )
            seen[key] = row
        return rows

    def get_public_indexing_summary(self) -> dict[str, int]:
        """Return aggregate source counts without loading the catalogue."""
        rows = self.fabric_repository.execute_read(self.PUBLIC_INDEXING_SUMMARY_SQL)
        if not rows:
            return {
                "total_menu_records": 0,
                "active_menu_records": 0,
                "active_public_menu_records": 0,
                "eligible_public_menu_records": 0,
            }
        row = rows[0]
        return {
            key: int(row.get(key) or 0)
            for key in (
                "total_menu_records",
                "active_menu_records",
                "active_public_menu_records",
                "eligible_public_menu_records",
            )
        }

    def get_record(
        self, reference_domain: str, reference_code: str, parent_code: str
    ) -> dict[str, Any] | None:
        domain = self._required_code(reference_domain, "reference_domain")
        code = self._required_code(reference_code, "reference_code")
        parent = self._parent_key(parent_code)
        rows = self.fabric_repository.execute_read(
            self.GET_RECORD_SQL, (domain, code, parent)
        )
        if not rows:
            return None
        if len(rows) > 1:
            raise RuntimeError("Fabric returned duplicate catalogue composite keys.")
        return rows[0]
