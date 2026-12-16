# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for garm_template."""

import base64
from unittest.mock import MagicMock

import pytest

import garm_template
from charm_state import SSHDebugInfo
from garm_api import GarmApiError

_CONN = SSHDebugInfo(host="h", port=10022, rsa_fingerprint="rsa-fp", ed25519_fingerprint="ed-fp")


def test_ssh_debug_info_env_vars():
    """
    arrange: One SSHDebugInfo connection.
    act: Call build_env_snippet() and prepend_after_shebang().
    assert: The patched script starts with the shebang, then contains
            all four TMATE_SERVER_* variables with correct values.
    """
    conn = SSHDebugInfo(
        host="10.10.0.5",
        port=2222,
        rsa_fingerprint="SHA256:rsa",
        ed25519_fingerprint="SHA256:ed",
    )
    base_script = "#!/bin/bash\necho 'hello'\n"

    snippet = garm_template.build_env_snippet([conn])
    patched = garm_template.prepend_after_shebang(base_script, snippet)

    assert patched.startswith("#!/bin/bash\n")
    assert "cat >> /home/runner/actions-runner/.env <<" in patched
    assert "TMATE_SERVER_HOST=10.10.0.5" in patched
    assert "TMATE_SERVER_PORT=2222" in patched
    assert "TMATE_SERVER_RSA_FINGERPRINT=SHA256:rsa" in patched
    assert "TMATE_SERVER_ED25519_FINGERPRINT=SHA256:ed" in patched
    assert "echo 'hello'" in patched


def test_prepend_after_shebang_no_shebang_prepends_at_start():
    """
    arrange: A script that does not start with a shebang and a snippet.
    act: Call prepend_after_shebang().
    assert: The snippet is prepended at the very start, on its own line, with the
            original script body preserved intact after it.
    """
    patched = garm_template.prepend_after_shebang("echo original\n", "echo injected\n")

    assert patched == "echo injected\necho original\n"


def test_prepend_after_shebang_separates_snippet_without_trailing_newline():
    """
    arrange: A shebang script and a snippet that is not newline-terminated.
    act: Call prepend_after_shebang().
    assert: The snippet does not run into the following body line — a newline is
            inserted so the injected code and the original body stay separate.
    """
    patched = garm_template.prepend_after_shebang("#!/bin/bash\necho body\n", "echo injected")

    assert patched == "#!/bin/bash\necho injected\necho body\n"


def test_prepend_after_shebang_no_shebang_unterminated_snippet():
    """
    arrange: A script with no shebang and a snippet that is not newline-terminated.
    act: Call prepend_after_shebang().
    assert: The snippet is prepended at the start, separated from the body by a
            newline so the two do not run together.
    """
    patched = garm_template.prepend_after_shebang("echo original", "echo injected")

    assert patched == "echo injected\necho original"


def test_prepend_after_shebang_empty_snippet_leaves_script_unchanged():
    """
    arrange: A script and an empty snippet.
    act: Call prepend_after_shebang().
    assert: The script is returned unchanged — no stray blank line is injected.
    """
    script = "#!/bin/bash\necho body\n"

    assert garm_template.prepend_after_shebang(script, "") == script


def test_apply_charmed_template_uses_shipped_base_without_fetching_it():
    """
    arrange: GARM has no templates and create_template returns an id.
    act: Apply the charmed template with no debug-ssh connections.
    assert: The shipped base is used, preserving its GARM template expressions,
            without fetching the base body from the GARM API.
    """
    client = MagicMock()
    client.list_templates.return_value = []
    client.create_template.return_value = MagicMock(id=7)

    result = garm_template.apply_charmed_template(client, [])

    assert result == 7
    client.get_template.assert_not_called()
    data = client.create_template.call_args.kwargs["data"]
    assert data.startswith(b"#!/bin/bash\n")
    assert b'METADATA_URL="{{ .MetadataURL }}"' in data
    assert b"USER=" in data


def test_apply_charmed_template_maintains_when_no_connections_and_charmed_exists():
    """
    arrange: list_templates returns a charmed template; no debug-ssh connections.
    act: Call apply_charmed_template() with an empty connections list.
    assert: The same charmed template id is returned without an update.
    """
    client = MagicMock()
    charmed = MagicMock()
    charmed.name = garm_template.GARM_CHARMED_TEMPLATE_NAME
    charmed.id = 5
    client.list_templates.return_value = [charmed]
    client.get_template.return_value = MagicMock(
        data=base64.b64encode(garm_template._build_charmed_template_data([])).decode()
    )

    result = garm_template.apply_charmed_template(client, [])

    assert result == 5
    client.delete_template.assert_not_called()
    client.create_template.assert_not_called()
    client.update_template.assert_not_called()


def test_build_charmed_template_data_is_deterministic_for_identical_inputs():
    """
    arrange: The shipped base and an empty debug-ssh connection list.
    act: Build the charmed template twice with the same inputs.
    assert: Both calls produce identical bytes, including the unrendered GARM fields.
    """
    first = garm_template._build_charmed_template_data([])
    second = garm_template._build_charmed_template_data([])

    assert first == second
    assert b'METADATA_URL="{{ .MetadataURL }}"' in first


def test_build_charmed_template_data_reports_missing_shipped_base(monkeypatch, tmp_path):
    """
    arrange: The configured shipped-base path does not exist.
    act: Build the charmed template.
    assert: CharmedTemplateError reports the unavailable packaged template.
    """
    monkeypatch.setattr(garm_template, "_BASE_TEMPLATE_PATH", tmp_path / "missing.tmpl")

    with pytest.raises(garm_template.CharmedTemplateError, match="Failed to read shipped base"):
        garm_template._build_charmed_template_data([])


def test_apply_charmed_template_syncs_when_connections_and_charmed_exists():
    """
    arrange: list_templates returns charmed; connections present; data differs.
    act: Call apply_charmed_template().
    assert: update_template is called (sync path).
    """
    client = MagicMock()
    charmed = MagicMock()
    charmed.name = garm_template.GARM_CHARMED_TEMPLATE_NAME
    charmed.id = 2
    client.list_templates.return_value = [charmed]

    client.get_template.return_value = MagicMock(data=None)

    garm_template.apply_charmed_template(client, [_CONN])

    client.update_template.assert_called_once()


def test_apply_charmed_template_propagates_garm_api_error_from_list_templates():
    """
    arrange: list_templates raises GarmApiError.
    act: Call apply_charmed_template().
    assert: GarmApiError propagates to the caller.
    """
    client = MagicMock()
    client.list_templates.side_effect = GarmApiError("boom")

    with pytest.raises(GarmApiError):
        garm_template.apply_charmed_template(client, [_CONN])


def test_build_charmed_template_data_prepends_snippet_after_shebang():
    """
    arrange: The charm-shipped base and one debug-ssh connection.
    act: Call _build_charmed_template_data().
    assert: Returned bytes start with the shebang and contain the original body
            plus all tmate environment variables.
    """
    result = garm_template._build_charmed_template_data([_CONN])

    decoded = result.decode()
    assert decoded.startswith("#!/bin/bash\n")
    assert f"TMATE_SERVER_HOST={_CONN.host}" in decoded
    assert f"TMATE_SERVER_PORT={_CONN.port}" in decoded
    assert f"TMATE_SERVER_RSA_FINGERPRINT={_CONN.rsa_fingerprint}" in decoded
    assert f"TMATE_SERVER_ED25519_FINGERPRINT={_CONN.ed25519_fingerprint}" in decoded
    assert 'METADATA_URL="{{ .MetadataURL }}"' in decoded


_PATCHED = b"patched-data"


@pytest.mark.parametrize(
    "charmed_exists, current_data, get_side_effect, write_side_effect, expected",
    [
        pytest.param(
            True,
            base64.b64encode(b"different").decode(),
            None,
            None,
            "update",
            id="exists-data-changed-updates",
        ),
        pytest.param(
            True,
            base64.b64encode(_PATCHED).decode(),
            None,
            None,
            "skip",
            id="exists-data-unchanged-skips",
        ),
        pytest.param(
            True,
            None,
            GarmApiError("unreachable"),
            None,
            "update",
            id="exists-get-raises-updates-anyway",
        ),
        pytest.param(
            True,
            None,
            None,
            GarmApiError("write error"),
            "raise",
            id="exists-update-fails-raises",
        ),
        pytest.param(False, None, None, None, "create", id="absent-creates"),
        pytest.param(
            False,
            None,
            None,
            GarmApiError("quota exceeded"),
            "raise",
            id="absent-create-fails-raises",
        ),
    ],
)
def test_sync_charmed_template(
    charmed_exists, current_data, get_side_effect, write_side_effect, expected
):
    """
    arrange: A charmed template (present or absent) plus the parametrized GARM behaviour.
    act: Call _sync_charmed_template() with a fixed patched body.
    assert: The expected GARM write happens (update/create/skip) or CharmedTemplateError raised.
    """
    client = MagicMock()
    charmed = None
    if charmed_exists:
        charmed = MagicMock()
        charmed.id = 42
        if get_side_effect is not None:
            client.get_template.side_effect = get_side_effect
        else:
            client.get_template.return_value = MagicMock(data=current_data)
    if write_side_effect is not None:
        target = client.update_template if charmed_exists else client.create_template
        target.side_effect = write_side_effect

    if expected == "raise":
        with pytest.raises(garm_template.CharmedTemplateError):
            garm_template._sync_charmed_template(client, charmed, _PATCHED, 1)
        return

    result = garm_template._sync_charmed_template(client, charmed, _PATCHED, 1)

    if expected == "update":
        client.update_template.assert_called_once_with(42, _PATCHED)
        client.create_template.assert_not_called()
        assert result == 42
    elif expected == "skip":
        client.update_template.assert_not_called()
        client.create_template.assert_not_called()
        assert result == 42
    elif expected == "create":
        client.create_template.assert_called_once()
        client.update_template.assert_not_called()


def test_apply_charmed_template_raises_when_charmed_has_no_id():
    """
    arrange: list_templates returns a charmed template whose id is None.
    act: Call apply_charmed_template().
    assert: CharmedTemplateError is raised before attempting any update.
    """
    client = MagicMock()
    charmed = MagicMock()
    charmed.name = garm_template.GARM_CHARMED_TEMPLATE_NAME
    charmed.id = None
    client.list_templates.return_value = [charmed]

    with pytest.raises(
        garm_template.CharmedTemplateError, match=garm_template.GARM_CHARMED_TEMPLATE_NAME
    ):
        garm_template.apply_charmed_template(client, [])


def test_env_snippet_resolves_runner_account_on_the_instance():
    """
    arrange: No debug-ssh connections.
    act: Call build_env_snippet().
    assert: The account is derived on the instance from the runner UID and
            written as USER and LOGNAME, with no account name baked into the
            template.
    """
    snippet = garm_template.build_env_snippet([])

    assert 'getent passwd "$(id -u runner)"' in snippet
    assert "printf 'USER=%s\\nLOGNAME=%s\\n'" in snippet
    assert "$runner_account" in snippet
    assert "USER=ubuntu" not in snippet
    assert "USER=runner" not in snippet


def test_env_snippet_guards_an_empty_lookup():
    """
    arrange: No debug-ssh connections.
    act: Call build_env_snippet().
    assert: The write is guarded, so a failed lookup cannot blank USER in .env.
    """
    snippet = garm_template.build_env_snippet([])

    assert '[ -n "$runner_account" ]' in snippet


def test_env_snippet_writes_tmate_vars_verbatim():
    """
    arrange: One debug-ssh connection.
    act: Call build_env_snippet().
    assert: The tmate variables go through a quoted heredoc, so values from the
            relation are not shell-expanded.
    """
    snippet = garm_template.build_env_snippet([_CONN])

    assert '<< "EOF"' in snippet
    assert f"TMATE_SERVER_HOST={_CONN.host}" in snippet
    assert f"TMATE_SERVER_PORT={_CONN.port}" in snippet


def test_build_charmed_template_data_sets_user_env_without_connections():
    """
    arrange: The shipped base and no debug-ssh connections.
    act: Call _build_charmed_template_data().
    assert: The rendered script resolves and writes the account, so every scale
            set referencing the charmed template gets the entries.
    """
    decoded = garm_template._build_charmed_template_data([]).decode()

    assert decoded.startswith("#!/bin/bash\n")
    assert 'getent passwd "$(id -u runner)"' in decoded
    assert "printf 'USER=%s\\nLOGNAME=%s\\n'" in decoded
    assert "TMATE_SERVER_HOST" not in decoded


def test_build_charmed_template_data_user_env_precedes_base_body():
    """
    arrange: The shipped base enables set -e after its shebang.
    act: Call _build_charmed_template_data() with no connections.
    assert: The env writer lands before the base body, so it runs before the
            base template enables set -e.
    """
    decoded = garm_template._build_charmed_template_data([]).decode()

    assert decoded.index("runner_account=") < decoded.index("set -e")
    assert decoded.index("printf 'USER=") < decoded.index("set -e")


def test_build_charmed_template_data_writes_user_env_once():
    """
    arrange: The shipped base and one debug-ssh connection.
    act: Call _build_charmed_template_data().
    assert: Exactly one USER assignment is written, and the tmate variables are
            still present alongside it.
    """
    decoded = garm_template._build_charmed_template_data([_CONN]).decode()
    written = [line for line in decoded.splitlines() if "USER=" in line]

    assert len(written) == 1
    assert "printf" in written[0]
    assert f"TMATE_SERVER_HOST={_CONN.host}" in decoded
