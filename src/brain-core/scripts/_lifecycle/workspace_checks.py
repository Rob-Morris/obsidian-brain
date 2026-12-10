"""Workspace diagnostics reuse the complete ownership scan without mutating it.

Every error here is a judgement finding (DD-082); ``JUDGEMENT_FINDINGS`` in
``_repair_common`` says what identifies each code. A per-file error whose
condition can change while the file stays the same declares the field values
or the rule that failed as evidence, so a changed condition reopens a
dismissal; prose never counts (DD-086).
"""

from pathlib import Path

from _common._workspace import BindingState, InvalidBindingCause, OwnershipRuleError

from .ownership_graph import read_ownership_graph


def binding_code(state: BindingState) -> str:
    """The finding code for a binding state that is a finding; the two settled states are none."""
    return f"workspace_binding_{state.value}"


# An unclassified folder is not a finding of its own: its cause, an unreadable router, is the router finding.
_REPORTED_BINDING_STATES = frozenset(BindingState) - {BindingState.VALID, BindingState.UNCONFIGURED,
                                                       BindingState.UNCLASSIFIED}

# The codes this module emits, by severity; ``report`` refuses any other, so a new code is declared here first.
ERROR_CODES = frozenset({
    "workspace_scan_unreadable",
    "workspace_reference_malformed",
    "workspace_reference_missing",
    "workspace_reference_archived",
    "workspace_reference_wrong_type",
    "workspace_hub_invalid",
    "workspace_ownership_invalid",
    "workspace_policy_invalid",
    "workspace_registry_missing",
    *(binding_code(state) for state in _REPORTED_BINDING_STATES),
})
INFO_CODES = frozenset({"workspace_relevance_missing", "workspace_relevance_malformed"})

# The binding causes that say the selected Brain has no row for the folder's key (DD-083 item 6).
_MISSING_ROW_CAUSES = frozenset({InvalidBindingCause.UNREGISTERED, InvalidBindingCause.REGISTRATION_MISMATCH})

# Named causes also form the stable evidence vocabulary for judgement findings.
OWNERSHIP_CAUSES = ("reference", "workspace_parent", "parent", "archived_parent", "membership", "parent_missing", "workspace_mismatch", "lineage")


def _ownership_failure(graph, record, complete_index):
    """The first ownership rule ``record`` breaks, as ``(cause, message)``, or None."""
    from _common._workspace import validate_ownership

    try:
        if record.reference:
            graph.resolve(record.reference)
    except ValueError as exc:
        return "reference", str(exc)
    if record.fields.get("type") == "living/workspace":
        try:
            validate_ownership(record.reference or record.path, record.fields, complete_index)
        except OwnershipRuleError as exc:
            return exc.cause, str(exc)
        except ValueError as exc:
            return "membership", str(exc)
    try:
        if record.parent:
            owner = graph.resolve(record.parent)
            if owner.archived and not record.archived:
                return "archived_parent", f"Active artefact has archived parent {record.parent}"
    except ValueError as exc:
        return "parent", str(exc)
    if record.fields.get("type") != "living/workspace":
        try:
            validate_ownership(record.reference or record.path, record.fields, complete_index)
        except OwnershipRuleError as exc:
            return exc.cause, str(exc)
        except ValueError as exc:
            return "membership", str(exc)
    try:
        graph.validate_lineage(record)
    except ValueError as exc:
        return "lineage", str(exc)
    return None


def workspace_findings(vault_root, router, *, workspace_dir=None, text_reader=None, graph=None,
                       workspace_verdict=None):
    """Brain-end workspace diagnostics, and the folder-end verdict for ``workspace_dir``.

    ``workspace_verdict`` is the verdict composition reached for that folder;
    a selected folder without one is a caller fault, because classifying here
    would classify a second time.
    """
    from _common._workspace import membership, require_workspace, workspace_policy, canonical_query_workspace

    findings = []

    def report(code, path, message, fix, *, severity="error", evidence=None):
        if code not in (ERROR_CODES if severity == "error" else INFO_CODES):
            raise ValueError(f"workspace_contract emits undeclared {severity} code {code!r}")
        finding = {"check": "workspace_contract", "code": code, "severity": severity,
                   "file": path, "message": message, "fix": fix}
        if evidence is not None:
            # Declared evidence fingerprints a judgement finding; prose never does.
            finding["evidence"] = evidence
        findings.append(finding)

    try:
        if graph is None:
            graph = read_ownership_graph(vault_root, text_reader=text_reader)
    except ValueError as exc:
        report("workspace_scan_unreadable", None, str(exc), "Repair the blocking source named in this message; consult any matching per-file unreadable_file finding, or check symlinks and bounds, then retry vault.check")
        return findings
    complete_index = {reference: {**items[0].fields, "path": items[0].path}
                      for reference, items in graph.identities.items() if len(items) == 1}
    for record in graph.records:
        reference = record.reference or record.path
        fields = record.fields
        workspace = None
        try:
            workspace = membership(reference, fields)
        except ValueError as exc:
            report("workspace_reference_malformed", record.path, str(exc), "Use artefact.set-workspace with an explicit destination; workspace hubs must remain self-scoped",
                   evidence={"workspace": fields.get("workspace")})
        archived_self = record.archived and fields.get("type") == "living/workspace" and workspace == record.reference
        if workspace and not archived_self:
            entry = router.get("artefact_index", {}).get(workspace)
            if entry is None:
                candidates = graph.identities.get(workspace, ())
                archived = any(item.archived for item in candidates)
                code = "workspace_reference_archived" if archived else "workspace_reference_missing"
                report(code, record.path, f"{workspace} has no current living workspace hub" + (" (archived identity)" if archived else ""),
                       "Restore the original hub or explicitly reassign affected artefacts; tags are not membership",
                       evidence={"workspace": workspace})
            elif entry.get("type") != "living/workspace":
                report("workspace_reference_wrong_type", record.path, f"{workspace} resolves to {entry.get('type')}, not living/workspace", "Restore the workspace hub's type/identity before mutating its members",
                       evidence={"workspace": workspace, "type": entry.get("type")})
            else:
                try:
                    require_workspace(router, workspace)
                except ValueError as exc:
                    report("workspace_hub_invalid", record.path, str(exc), "Repair the hub's self-scope and ownership explicitly",
                           evidence={"workspace": workspace})
        failure = _ownership_failure(graph, record, complete_index)
        if failure is not None:
            cause, message = failure
            evidence = {"cause": cause, "parent": fields.get("parent")}
            if cause in {"membership", "workspace_mismatch"}:
                evidence["workspace"] = fields.get("workspace")
            fix = ("Clear the workspace record's structural parent explicitly; use workspace.update-policy "
                   "for an optional default_parent belonging to this workspace"
                   if cause == "workspace_parent" else
                   "Use artefact.set-workspace recursively with an explicit replacement/cleared root parent, or repair the living owner identity")
            report("workspace_ownership_invalid", record.path, message, fix,
                   evidence=evidence)
        if fields.get("type") == "living/workspace":
            try:
                workspace_policy(router, workspace, fields)
            except ValueError as exc:
                report("workspace_policy_invalid", record.path, str(exc), "Use workspace.update-policy to replace/clear the shared parent or tags",
                       evidence={"default_parent": fields.get("default_parent"), "default_tags": fields.get("default_tags")})
        tags = fields.get("tags", ())
        if isinstance(tags, (list, tuple)):
            for tag in sorted({tag for tag in tags if isinstance(tag, str) and tag.startswith("workspace/")}):
                try:
                    reference = canonical_query_workspace(tag)
                except ValueError:
                    report("workspace_relevance_malformed", record.path,
                           f"Workspace relevance tag is not canonical: {tag}",
                           "Review the association and explicitly replace it with workspace/{key}, or remove it; tags never adopt ownership",
                           severity="info", evidence={"workspace": tag})
                    continue
                if reference not in graph.identities:
                    report("workspace_relevance_missing", record.path,
                           f"Workspace relevance target is missing: {reference}",
                           "Preserve historical relevance or explicitly correct/remove the tag; create a workspace only when intended, never adopt from tags",
                           severity="info", evidence={"workspace": reference})
    if workspace_dir is not None and workspace_dir.resolve() != Path(vault_root).resolve():
        verdict = workspace_verdict
        if verdict is None:
            raise TypeError("a selected folder is classified once, by its caller; pass workspace_verdict")
        manifest_path = str(verdict.metadata.source_path or verdict.metadata.manifest_path)
        if verdict.state is BindingState.TERMINAL_INACTIVE:
            report(binding_code(verdict.state), manifest_path, verdict.guidance,
                   "Reactivate the workspace hub before scoped mutation", evidence={"workspace": verdict.reference})
        elif verdict.state is BindingState.CONFIGURED_INVALID:
            details = verdict.details
            # Evidence is the declared condition only; the commands and manual fix are prose (DD-086).
            evidence = {"reason": details.reason, "field": details.field, "workspace": verdict.reference}
            code = ("workspace_registry_missing" if verdict.cause in _MISSING_ROW_CAUSES
                    else "workspace_binding_configured_invalid")
            report(code, manifest_path, details.message, details.fix, evidence=evidence)
        # An unclassified folder adds nothing: run_checks reports its unreadable router as the router finding.
    return findings
