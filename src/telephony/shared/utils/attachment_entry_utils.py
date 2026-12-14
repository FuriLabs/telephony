# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Furi Labs
#
# Authors:
# Bardia Moshiri <bardia@furilabs.com>
# Alaraajavamma <aki@urheiluaki.fi>

def attachment_file(entry):
    """A stored attachment is either a bare path or a record carrying the path, type and name, and both shapes share one column."""
    if isinstance(entry, dict):
        return str(entry.get("path") or entry.get("filepath") or "")
    return str(entry or "")
