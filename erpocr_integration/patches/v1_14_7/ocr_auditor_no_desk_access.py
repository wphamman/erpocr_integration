"""v1.14.7 adds the read-only OCR Auditor role. The doctype sync creates it with Desk access
before after_migrate's create-only seed runs, so the seed's desk_access = 0 never lands.
Turn Desk access off once, right after the sync created it. See install.remove_auto_desk_access."""

from erpocr_integration.install import remove_auto_desk_access


def execute() -> None:
	remove_auto_desk_access()
