import json

import pytest

from filingcabinet import db, organize, taxonomy

TAXONOMY = {
    "version": 1,
    "doc_types": ["invoice", "statement"],
    "parties": {"northwind": {"display": "Northwind", "aliases": ["northwind ltd"]}},
    "rules": [
        {
            "id": "northwind-invoice",
            "party": "northwind",
            "doc_type": "invoice",
            "all": ["northwind"],
            "any": ["invoice"],
            "folder": "Suppliers/Northwind",
            "tags": ["supplier"],
            "priority": 100,
        }
    ],
}


def _tax(mapping=None):
    return taxonomy.Taxonomy.from_mapping(mapping or TAXONOMY)


def _migrated():
    conn = db.connect(":memory:")
    db.migrate(conn)
    return conn


def _add_document(conn, rel_path, text, sha=None):
    sha = sha or f"sha-{rel_path}"
    cursor = conn.execute(
        "INSERT INTO document (sha256, size_bytes, ocr_text, first_seen_at, updated_at) "
        "VALUES (?, 1, ?, 'now', 'now')",
        (sha, text),
    )
    document_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO occurrence (document_id, rel_path, mtime, size_bytes, seen_at) "
        "VALUES (?, ?, 0.0, 1, 'now')",
        (document_id, rel_path),
    )
    return document_id


# --- render_name -------------------------------------------------------------------------


def test_render_name_drops_a_missing_field_with_its_separator():
    template = organize.DEFAULT_TEMPLATE
    full = {"doc_date": "2026-02-03", "party": "Northwind", "doc_type": "invoice",
            "detail": "camden"}
    assert organize.render_name(template, full) == "2026-02-03_Northwind_invoice_camden"
    assert organize.render_name(template, {**full, "detail": None}) == \
        "2026-02-03_Northwind_invoice"
    assert organize.render_name(template, {**full, "party": None}) == \
        "2026-02-03_invoice_camden"
    only_type = {**full, "doc_date": None, "party": None, "detail": None}
    assert organize.render_name(template, only_type) == "invoice"


def test_render_name_with_every_field_empty_is_empty():
    fields = dict.fromkeys(organize.TEMPLATE_FIELDS)
    assert organize.render_name(organize.DEFAULT_TEMPLATE, fields) == ""


def test_render_name_rejects_an_unknown_placeholder():
    with pytest.raises(taxonomy.TaxonomyError, match="unknown field"):
        organize.render_name("{party}_{nope}", {"party": "x"})


def test_render_name_rejects_an_empty_template():
    with pytest.raises(taxonomy.TaxonomyError):
        organize.render_name("   ", {"party": "x"})


def test_render_name_never_treats_a_value_as_a_template():
    """A document containing `{party}` must not influence rendering (no str.format)."""
    rendered = organize.render_name(
        "{doc_type}", {"doc_type": "{party}", "party": "SECRET"}
    )
    assert "SECRET" not in rendered


def test_render_name_rejects_a_template_that_renders_a_path():
    with pytest.raises(taxonomy.TaxonomyError, match="renders a path"):
        organize.render_name("{party}/{doc_type}", {"party": "a", "doc_type": "b"})


# --- sanitize_component ------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        ("../../etc/passwd", "etc_passwd"),
        ("a/b", "a_b"),
        ("a\\b", "a_b"),
        ("CON", "_CON"),
        ("con.pdf", "_con.pdf"),
        ("lpt9", "_lpt9"),
        ('trailing. ', "trailing"),
        ("a\x00b\x1fc", "abc"),  # control characters are dropped, not padded into separators
        ('bad<>:"|?*chars', "bad_chars"),
        ("", ""),
        (None, ""),
        ("   ", ""),
    ],
)
def test_sanitize_component(value, expected):
    assert organize.sanitize_component(value) == expected


def test_sanitize_component_caps_length():
    assert len(organize.sanitize_component("x" * 300)) == organize.MAX_COMPONENT_CHARS


def test_sanitize_component_folds_non_ascii_without_leaking_separators():
    out = organize.sanitize_component("Müller & Co / Bücher")
    assert "/" not in out and "\\" not in out and out == "M_ller_Co_B_cher"


# --- build_plan --------------------------------------------------------------------------


def test_build_plan_marks_a_rule_match(tmp_path):
    conn = _migrated()
    document_id = _add_document(conn, "inbox/scan1.pdf", "Northwind tax invoice no 7")
    entries, summary = build(conn, tmp_path)
    entry = entries[0]
    assert entry.document_id == document_id
    assert entry.provenance == "rule" and entry.rule_id == "northwind-invoice"
    assert entry.status == organize.STATUS_MOVE
    assert entry.target_path == "Suppliers/Northwind/Northwind_invoice.pdf"
    assert entry.tags == ("supplier",)
    assert summary.move == 1 and summary.rule_matched == 1 and summary.unclassified == 0


def build(conn, root, **kwargs):
    kwargs.setdefault("taxonomy", _tax())
    kwargs.setdefault("template", organize.DEFAULT_TEMPLATE)
    return organize.build_plan(conn, root, **kwargs)


def test_build_plan_uses_a_date_from_the_text(tmp_path):
    conn = _migrated()
    _add_document(conn, "scan.pdf", "Northwind invoice dated 2026-02-03")
    entries, _ = build(conn, tmp_path)
    assert entries[0].fields["doc_date"] == "2026-02-03"
    assert entries[0].target_name == "2026-02-03_Northwind_invoice.pdf"
    assert entries[0].date_source == "first"  # a rule with no date keys is first-date-wins


# A statement front page as OCR'd: an issue date, then both ends of the statement period. The
# date a human files by is the period end, which is neither the first nor the only date here.
STATEMENT_TEXT = (
    "Northwind statement of account. Issued 12 March 2026. "
    "Statement period 1 February 2026 to 28 February 2026."
)
STATEMENT_TAXONOMY = {
    **TAXONOMY,
    "rules": [
        {
            "id": "northwind-statement",
            "party": "northwind",
            "doc_type": "statement",
            "all": ["northwind"],
            "any": ["statement of account"],
            "date_regex": r"\bto\s+([^.]{0,30})",
            "folder": "Suppliers/Northwind",
            "priority": 100,
        }
    ],
}


def test_a_rule_date_regex_picks_the_statement_period_end(tmp_path):
    """AC 4's in-repo substitute for re-running the pilot: the period end, not the first date."""
    conn = _migrated()
    _add_document(conn, "scan.pdf", STATEMENT_TEXT)
    entries, _ = build(conn, tmp_path, taxonomy=_tax(STATEMENT_TAXONOMY))
    entry = entries[0]
    assert entry.fields["doc_date"] == "2026-02-28" and entry.date_source == "rule-regex"
    assert entry.target_name == "2026-02-28_Northwind_statement.pdf"


def test_a_rule_date_selector_picks_the_last_date(tmp_path):
    conn = _migrated()
    _add_document(conn, "scan.pdf", STATEMENT_TEXT)
    rule = {**STATEMENT_TAXONOMY["rules"][0], "date": "last"}
    del rule["date_regex"]
    entries, _ = build(conn, tmp_path, taxonomy=_tax({**TAXONOMY, "rules": [rule]}))
    assert entries[0].fields["doc_date"] == "2026-02-28"
    assert entries[0].date_source == "last"


def test_an_agent_date_outranks_the_rules_date_regex(tmp_path):
    conn = _migrated()
    document_id = _add_document(conn, "scan.pdf", STATEMENT_TEXT)
    organize.record_agent_classification(
        conn, document_id, party="Northwind", doc_type="statement", doc_date="2026-01-31"
    )
    entries, _ = build(conn, tmp_path, taxonomy=_tax(STATEMENT_TAXONOMY))
    assert entries[0].fields["doc_date"] == "2026-01-31"
    assert entries[0].date_source == "agent"


# --- issue #26: per-rule detail selection ---------------------------------------------------

DETAIL_TEXT = "Northwind invoice no 7 - ref: AB-1234 - delivered to the depot"
DETAIL_TAXONOMY = {
    **TAXONOMY,
    "rules": [{**TAXONOMY["rules"][0], "detail_regex": r"ref:\s*(\S+)"}],
}


def test_a_rule_detail_regex_lands_in_the_proposed_name(tmp_path):
    conn = _migrated()
    _add_document(conn, "scan.pdf", DETAIL_TEXT)
    entries, _ = build(conn, tmp_path, taxonomy=_tax(DETAIL_TAXONOMY))
    entry = entries[0]
    assert entry.fields["detail"] == "AB-1234" and entry.detail_source == "rule-regex"
    assert entry.target_name == "Northwind_invoice_AB-1234.pdf"


def test_a_static_detail_is_sourced_rule(tmp_path):
    conn = _migrated()
    _add_document(conn, "scan.pdf", DETAIL_TEXT)
    rule = {**TAXONOMY["rules"][0], "detail": "depot"}
    entries, _ = build(conn, tmp_path, taxonomy=_tax({**TAXONOMY, "rules": [rule]}))
    assert entries[0].fields["detail"] == "depot" and entries[0].detail_source == "rule"


def test_a_rule_naming_no_detail_has_no_detail_source(tmp_path):
    conn = _migrated()
    _add_document(conn, "scan.pdf", DETAIL_TEXT)
    entries, _ = build(conn, tmp_path)
    assert entries[0].fields["detail"] is None and entries[0].detail_source is None


def test_an_unclassified_entry_has_no_detail_source(tmp_path):
    conn = _migrated()
    _add_document(conn, "mystery.pdf", "nothing recognisable here")
    entries, _ = build(conn, tmp_path)
    assert entries[0].detail_source is None


def test_an_agent_detail_outranks_the_rules_detail_regex(tmp_path):
    conn = _migrated()
    document_id = _add_document(conn, "scan.pdf", DETAIL_TEXT)
    organize.record_agent_classification(
        conn, document_id, party="Northwind", doc_type="invoice", detail="camden"
    )
    entries, _ = build(conn, tmp_path, taxonomy=_tax(DETAIL_TAXONOMY))
    assert entries[0].fields["detail"] == "camden" and entries[0].detail_source == "agent"


def test_an_agent_verdict_without_a_detail_has_no_detail_source(tmp_path):
    """An agent verdict is the whole classification: it does not fall back to a rule's keys."""
    conn = _migrated()
    document_id = _add_document(conn, "scan.pdf", DETAIL_TEXT)
    organize.record_agent_classification(conn, document_id, party="Acme", doc_type="invoice")
    entries, _ = build(conn, tmp_path, taxonomy=_tax(DETAIL_TAXONOMY))
    assert entries[0].fields["detail"] is None and entries[0].detail_source is None


def test_a_detail_regex_capture_cannot_steer_the_target_out_of_the_root(tmp_path):
    """The capture is OCR text on its way to a filename: `sanitize_component` is the guard."""
    conn = _migrated()
    _add_document(conn, "scan.pdf", "Northwind invoice no 7 - ref: ../../../etc/passwd - x")
    entries, _ = build(conn, tmp_path, taxonomy=_tax(DETAIL_TAXONOMY))
    entry = entries[0]
    assert entry.fields["detail"] == "../../../etc/passwd"  # raw in `fields`, by design
    assert entry.target_path == "Suppliers/Northwind/Northwind_invoice_etc_passwd.pdf"


def test_build_plan_leaves_an_unmatched_document_unclassified(tmp_path):
    conn = _migrated()
    _add_document(conn, "mystery.pdf", "nothing recognisable here")
    entries, summary = build(conn, tmp_path)
    assert entries[0].date_source is None  # unclassified: no selector ever ran
    assert entries[0].status == organize.STATUS_UNCLASSIFIED
    assert entries[0].provenance is None and entries[0].target_path is None
    assert summary.unclassified == 1 and summary.move == 0


def test_an_agent_verdict_outranks_a_competing_rule(tmp_path):
    conn = _migrated()
    document_id = _add_document(conn, "scan.pdf", "Northwind invoice no 7")
    organize.record_agent_classification(
        conn, document_id, party="Acme", doc_type="statement", folder="Banking"
    )
    entries, summary = build(conn, tmp_path)
    entry = entries[0]
    assert entry.provenance == "agent" and entry.rule_id is None
    assert entry.target_path == "Banking/Acme_statement.pdf"
    assert summary.agent_matched == 1 and summary.rule_matched == 0


def test_a_target_equal_to_the_current_path_is_a_noop(tmp_path):
    conn = _migrated()
    document_id = _add_document(conn, "Suppliers/Northwind/Northwind_invoice.pdf", "x")
    organize.record_agent_classification(
        conn, document_id, party="Northwind", doc_type="invoice", folder="Suppliers/Northwind"
    )
    entries, summary = build(conn, tmp_path)
    assert entries[0].status == organize.STATUS_NOOP and summary.noop == 1


def test_two_documents_rendering_one_name_are_suffixed_not_dropped(tmp_path):
    """#26: the second claimer is retargeted, not dropped, so both stay in the plan.

    The suffix *value* is content-derived and therefore stable; which twin keeps the plain name
    follows `ORDER BY document_id`, so a re-ingest that renumbers documents may swap them. That
    is acceptable - both entries are proposals a human reviews.
    """
    conn = _migrated()
    _add_document(conn, "a.pdf", "Northwind invoice one", sha="a" * 64)
    _add_document(conn, "b.pdf", "Northwind invoice two", sha="b" * 64)
    entries, summary = build(conn, tmp_path)
    assert [e.status for e in entries] == [organize.STATUS_MOVE, organize.STATUS_MOVE]
    assert entries[0].target_name == "Northwind_invoice.pdf"
    assert entries[1].target_name == "Northwind_invoice_bbbbbb.pdf"
    assert entries[1].target_path == "Suppliers/Northwind/Northwind_invoice_bbbbbb.pdf"
    assert entries[1].note == f"suffixed: collision with document {entries[0].document_id}"
    assert entries[0].note is None
    assert summary.collision == 0 and summary.move == 2

    again, _ = build(conn, tmp_path)  # AC 2: the suffix is stable across runs
    assert [e.target_name for e in again] == [e.target_name for e in entries]


def test_a_document_without_a_usable_sha_stays_a_collision(tmp_path):
    """No junk suffix from a malformed hash: degrade to today's behaviour instead."""
    conn = _migrated()
    _add_document(conn, "a.pdf", "Northwind invoice one", sha="a" * 64)
    _add_document(conn, "b.pdf", "Northwind invoice two", sha="not-hex")
    entries, summary = build(conn, tmp_path)
    assert [e.status for e in entries] == [organize.STATUS_MOVE, organize.STATUS_COLLISION]
    assert "already claims" in entries[1].note
    assert summary.collision == 1


def test_a_foreign_file_at_the_suffixed_name_still_collides(tmp_path):
    """The suffixed target is re-probed on disk: an existing file no plan entry owns wins."""
    conn = _migrated()
    _add_document(conn, "a.pdf", "Northwind invoice one", sha="a" * 64)
    _add_document(conn, "b.pdf", "Northwind invoice two", sha="b" * 64)
    folder = tmp_path / "Suppliers" / "Northwind"
    folder.mkdir(parents=True)
    (folder / "Northwind_invoice_bbbbbb.pdf").write_bytes(b"not ours")
    entries, summary = build(conn, tmp_path)
    assert entries[1].status == organize.STATUS_COLLISION and summary.collision == 1


def test_a_document_already_at_its_suffixed_name_is_a_noop_on_re_propose(tmp_path):
    """The idempotency hinge: a noop claims its key, so re-proposing after `apply` does not
    hand the already-filed twin a fresh collision."""
    conn = _migrated()
    _add_document(
        conn, "Suppliers/Northwind/Northwind_invoice.pdf", "Northwind invoice one", sha="a" * 64
    )
    _add_document(
        conn,
        "Suppliers/Northwind/Northwind_invoice_bbbbbb.pdf",
        "Northwind invoice two",
        sha="b" * 64,
    )
    entries, summary = build(conn, tmp_path)
    assert [e.status for e in entries] == [organize.STATUS_NOOP, organize.STATUS_NOOP]
    assert summary.collision == 0 and summary.noop == 2


def test_two_documents_with_two_digit_year_dates_do_not_collide(tmp_path):
    """The reported failure in miniature (#25): same party and doc type, dates the parser used
    to miss, so both rendered one name. Synthetic receipt-shaped text - the real corpus is
    instance-side and no user document enters this repo (Architecture §9), so this is the
    in-repo proxy for re-running `propose --dry-run` on it."""
    conn = _migrated()
    _add_document(conn, "a.pdf", "Northwind invoice 3/8/26 qty 30", sha="sha-a")
    _add_document(conn, "b.pdf", "Northwind invoice Date Filled: 12/3/25 qty 90", sha="sha-b")
    entries, summary = build(conn, tmp_path)
    assert [e.status for e in entries] == [organize.STATUS_MOVE, organize.STATUS_MOVE]
    assert sorted(e.target_name for e in entries) == [
        "2025-03-12_Northwind_invoice.pdf",
        "2026-08-03_Northwind_invoice.pdf",
    ]
    assert summary.collision == 0 and summary.move == 2


def test_a_target_already_on_disk_collides(tmp_path):
    conn = _migrated()
    _add_document(conn, "a.pdf", "Northwind invoice one")
    existing = tmp_path / "Suppliers" / "Northwind"
    existing.mkdir(parents=True)
    (existing / "Northwind_invoice.pdf").write_bytes(b"already here")
    entries, summary = build(conn, tmp_path)
    assert entries[0].status == organize.STATUS_COLLISION and summary.collision == 1
    assert "already exists on disk" in entries[0].note


def test_a_folder_escaping_the_root_is_an_error_never_a_move(tmp_path):
    """Guard layer 3: even if a verdict folder slipped through, the resolved target must be in."""
    conn = _migrated()
    document_id = _add_document(conn, "a.pdf", "x")
    organize.record_agent_classification(conn, document_id, party="Acme", doc_type="invoice")
    conn.execute(
        "UPDATE classification SET folder = ? WHERE document_id = ?",
        ("../../outside", document_id),
    )
    entries, summary = build(conn, tmp_path)
    assert entries[0].status == organize.STATUS_ERROR and entries[0].target_path is None
    assert "outside the document root" in entries[0].note
    assert summary.errors == 1 and summary.move == 0


def test_ocr_text_cannot_steer_the_target_out_of_the_root(tmp_path):
    conn = _migrated()
    tax = _tax(
        {
            **TAXONOMY,
            "rules": [{"id": "r", "doc_type": "invoice", "any": ["invoice"], "priority": 1}],
        }
    )
    document_id = _add_document(conn, "a.pdf", "invoice")
    organize.record_agent_classification(
        conn, document_id, party="../../../etc/passwd", doc_type="invoice"
    )
    entries, _ = build(conn, tmp_path, taxonomy=tax)
    assert entries[0].status == organize.STATUS_MOVE
    assert entries[0].target_path == "etc_passwd_invoice.pdf"


def test_build_plan_skips_documents_with_no_live_occurrence(tmp_path):
    conn = _migrated()
    document_id = _add_document(conn, "gone.pdf", "Northwind invoice")
    conn.execute(
        "UPDATE occurrence SET missing_since = 'now' WHERE document_id = ?", (document_id,)
    )
    entries, summary = build(conn, tmp_path)
    assert entries == [] and summary.documents == 0


def test_build_plan_honours_limit_and_document_filters(tmp_path):
    conn = _migrated()
    first = _add_document(conn, "a.pdf", "Northwind invoice a", sha="sha-a")
    _add_document(conn, "b.pdf", "Northwind invoice b", sha="sha-b")
    entries, _ = build(conn, tmp_path, limit=1)
    assert len(entries) == 1
    entries, _ = build(conn, tmp_path, document_id=first)
    assert [e.document_id for e in entries] == [first]


def test_build_plan_requires_a_migrated_database(tmp_path):
    with pytest.raises(db.NotMigratedError):
        build(db.connect(":memory:"), tmp_path)


def test_build_plan_writes_nothing_to_the_index(tmp_path):
    conn = _migrated()
    _add_document(conn, "a.pdf", "Northwind invoice")
    build(conn, tmp_path)
    row = conn.execute("SELECT doc_date, party, doc_type, detail FROM document").fetchone()
    assert tuple(row) == (None, None, None, None)  # propose never commits; apply (#6) does
    assert conn.execute("SELECT COUNT(*) FROM classification").fetchone()[0] == 0


# --- write_plan --------------------------------------------------------------------------


def test_write_plan_round_trips(tmp_path):
    conn = _migrated()
    _add_document(conn, "a.pdf", "Northwind invoice for Bücher")
    entries, summary = build(conn, tmp_path)
    target = tmp_path / "plans" / "plan.json"
    written = organize.write_plan(
        entries, summary, target,
        plan_id="plan-test", root=tmp_path, taxonomy_path=tmp_path / "taxonomy.toml",
        template=organize.DEFAULT_TEMPLATE,
    )
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert payload["plan_version"] == organize.PLAN_VERSION
    assert payload["plan_id"] == "plan-test" and payload["template"] == organize.DEFAULT_TEMPLATE
    assert payload["summary"]["documents"] == 1
    assert list(payload["entries"][0]) == [
        "document_id", "sha256", "current_path", "target_path", "folder", "target_name",
        "fields", "tags", "provenance", "rule_id", "date_source", "detail_source", "status",
        "note", "current_mtime", "current_size",
    ]
    assert not list(target.parent.glob("*.tmp"))  # atomic write leaves no scratch behind


def test_build_plan_records_the_stability_baseline_apply_checks(tmp_path):
    """Every entry carries the occurrence (mtime, size) pair, so `apply` compares against the
    file as it was when the plan was built rather than against an index `ingest` may have
    refreshed since."""
    conn = _migrated()
    _add_document(conn, "inbox/scan1.pdf", "Northwind tax invoice no 7")
    conn.execute("UPDATE occurrence SET mtime = 1234.5, size_bytes = 4096")
    entries, _ = build(conn, tmp_path)
    assert (entries[0].current_mtime, entries[0].current_size) == (1234.5, 4096)


def test_build_plan_records_the_baseline_on_an_unclassified_entry_too(tmp_path):
    conn = _migrated()
    _add_document(conn, "inbox/mystery.pdf", "nothing a rule matches")
    conn.execute("UPDATE occurrence SET mtime = 7.0, size_bytes = 11")
    entries, _ = build(conn, tmp_path)
    assert entries[0].status == organize.STATUS_UNCLASSIFIED
    assert (entries[0].current_mtime, entries[0].current_size) == (7.0, 11)


def test_plan_document_tolerates_a_row_without_the_baseline_columns(tmp_path):
    """`plan_document`'s unit callers pass hand-built dict rows; a missing key is not an error."""
    row = {"document_id": 1, "sha256": "s", "ocr_text": "Northwind invoice", "rel_path": "a.pdf",
           "agent_provenance": None}
    entry = organize.plan_document(
        row, taxonomy=_tax(), template=organize.DEFAULT_TEMPLATE, root=tmp_path
    )
    assert entry.current_mtime is None and entry.current_size is None


def test_new_plan_id_shape():
    plan_id = organize.new_plan_id()
    assert plan_id.startswith("plan-") and len(plan_id.split("-")) == 3


# --- record_agent_classification / suggested_rule ----------------------------------------


def test_record_agent_classification_upserts():
    conn = _migrated()
    document_id = _add_document(conn, "a.pdf", "x")
    organize.record_agent_classification(conn, document_id, party="First", tags=["a"])
    verdict = organize.record_agent_classification(
        conn, document_id, party="Second", doc_type="invoice", tags=["b", "c"]
    )
    rows = conn.execute("SELECT party, tags, provenance FROM classification").fetchall()
    assert len(rows) == 1
    assert rows[0]["party"] == "Second" and rows[0]["provenance"] == "agent"
    assert json.loads(rows[0]["tags"]) == ["b", "c"]
    assert verdict["tags"] == ["b", "c"]


def test_record_agent_classification_rejects_bad_input():
    conn = _migrated()
    document_id = _add_document(conn, "a.pdf", "x")
    with pytest.raises(ValueError, match="no document"):
        organize.record_agent_classification(conn, 9999, party="x")
    with pytest.raises(ValueError, match="empty verdict"):
        organize.record_agent_classification(conn, document_id)
    with pytest.raises(ValueError, match="empty verdict"):
        organize.record_agent_classification(conn, document_id, party="   ")
    with pytest.raises(ValueError, match="ISO"):
        organize.record_agent_classification(conn, document_id, doc_date="3 Feb 2026")
    with pytest.raises(ValueError, match="folder"):
        organize.record_agent_classification(conn, document_id, folder="../escape")
    with pytest.raises(ValueError, match="folder"):
        organize.record_agent_classification(conn, document_id, folder="/etc")


def test_suggested_rule_is_paste_ready_toml():
    import tomllib

    verdict = {"party": "Acme Mutual", "doc_type": "policy", "folder": "Insurance",
               "tags": ["insurance"]}
    stanza = organize.suggested_rule(verdict)
    assert stanza.startswith("[[rules]]")
    parsed = tomllib.loads(stanza)
    rule = parsed["rules"][0]
    assert rule["doc_type"] == "policy" and rule["folder"] == "Insurance"
    assert rule["tags"] == ["insurance"] and rule["priority"] == 100
    assert "acme" in rule["id"]


def test_suggested_rule_survives_a_hostile_verdict():
    import tomllib

    stanza = organize.suggested_rule({"party": 'x"\nid = "pwned', "doc_type": None})
    assert len(tomllib.loads(stanza)["rules"]) == 1


# --- inbox prefix (#43) ------------------------------------------------------------------


def _add_occurrence(conn, document_id, rel_path, *, mtime=0.0, size=1, missing=None):
    conn.execute(
        "INSERT INTO occurrence (document_id, rel_path, mtime, size_bytes, seen_at, "
        "missing_since) VALUES (?, ?, ?, ?, 'now', ?)",
        (document_id, rel_path, mtime, size, missing),
    )


def test_build_plan_prefix_selects_only_live_inbox_documents(tmp_path):
    conn = _migrated()
    _add_document(conn, "filed.pdf", "x")
    _add_document(conn, "_inboxold/near.pdf", "x")
    _add_document(conn, "Xinbox/wild.pdf", "x")
    wanted = _add_document(conn, "_inbox/new.pdf", "x")
    gone = _add_document(conn, "elsewhere.pdf", "x")
    _add_occurrence(conn, gone, "_inbox/gone.pdf", missing="now")
    entries, summary = build(conn, tmp_path, rel_prefix="_inbox")
    assert [e.document_id for e in entries] == [wanted] and summary.documents == 1


def test_build_plan_prefix_composes_with_limit_and_document(tmp_path):
    conn = _migrated()
    outside = _add_document(conn, "filed.pdf", "x")
    first = _add_document(conn, "_inbox/a.pdf", "x")
    second = _add_document(conn, "_inbox/b.pdf", "x")

    def ids(**kwargs):
        return [e.document_id for e in build(conn, tmp_path, rel_prefix="_inbox", **kwargs)[0]]

    assert ids(limit=1) == [first]
    assert ids(document_id=second) == [second]
    assert ids(document_id=second, limit=5) == [second]
    assert ids(document_id=outside) == []


def test_build_plan_prefix_plans_the_inbox_copy_not_the_filed_one(tmp_path):
    target = "Suppliers/Northwind/2026-02-03_Northwind_invoice.pdf"
    conn = _migrated()
    document_id = _add_document(conn, target, "Northwind invoice dated 2026-02-03")
    _add_occurrence(conn, document_id, "_inbox/again.pdf", mtime=5.0, size=9)
    (tmp_path / target).parent.mkdir(parents=True)
    (tmp_path / target).write_bytes(b"x")

    (entry,), summary = build(conn, tmp_path, rel_prefix="_inbox")
    assert (entry.current_path, entry.current_mtime, entry.current_size) == (
        "_inbox/again.pdf", 5.0, 9)
    assert entry.status == organize.STATUS_COLLISION and summary.move == 0
    assert entry.note == f"{target} already exists on disk"


def test_build_plan_prefix_plans_the_lower_of_two_inbox_copies(tmp_path):
    conn = _migrated()
    document_id = _add_document(conn, "filed.pdf", "x")
    _add_occurrence(conn, document_id, "_inbox/one.pdf")
    _add_occurrence(conn, document_id, "_inbox/two.pdf")
    entries, _ = build(conn, tmp_path, rel_prefix="_inbox")
    assert [e.current_path for e in entries] == ["_inbox/one.pdf"]


def test_build_plan_without_a_prefix_is_unchanged(tmp_path):
    conn = _migrated()
    document_id = _add_document(conn, "filed.pdf", "x")
    _add_occurrence(conn, document_id, "_inbox/one.pdf")
    _add_document(conn, "_inbox/two.pdf", "x")
    plain, _ = build(conn, tmp_path)
    assert [e.current_path for e in plain] == ["filed.pdf", "_inbox/two.pdf"]
    assert build(conn, tmp_path, rel_prefix=None)[0] == plain
    assert build(conn, tmp_path, rel_prefix="")[0] == plain  # the inbox is the root itself
