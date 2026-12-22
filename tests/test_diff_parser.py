"""4.2: unified diff -> changed (added) line numbers on the new-file side."""

import pytest

from reviewer.diff_parser import DiffParseError, changed_lines

TWO_FILES = """\
diff --git a/shop/catalog.py b/shop/catalog.py
index 1111111..2222222 100644
--- a/shop/catalog.py
+++ b/shop/catalog.py
@@ -3,6 +3,7 @@ import sqlite3
 a
 b
-c
+C
+D
 e
 f
 g
@@ -40,3 +41,4 @@ def get_product(conn, sku):
 x
 y
+z
 w
diff --git a/tests/test_catalog.py b/tests/test_catalog.py
index 3333333..4444444 100644
--- a/tests/test_catalog.py
+++ b/tests/test_catalog.py
@@ -1 +1 @@
-old
+new
"""


def test_two_files_several_hunks():
    assert changed_lines(TWO_FILES) == {
        "shop/catalog.py": [5, 6, 43],
        "tests/test_catalog.py": [1],  # '@@ -1 +1 @@': a count of 1 when it is left out
    }


def test_new_file():
    diff = """\
diff --git a/shop/new.py b/shop/new.py
new file mode 100644
index 0000000..5555555
--- /dev/null
+++ b/shop/new.py
@@ -0,0 +1,3 @@
+one
+two
+three
"""
    assert changed_lines(diff) == {"shop/new.py": [1, 2, 3]}


def test_deleted_file_is_left_out():
    diff = """\
diff --git a/shop/old.py b/shop/old.py
deleted file mode 100644
index 5555555..0000000
--- a/shop/old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-one
-two
"""
    assert changed_lines(diff) == {}


def test_deletion_only_hunk_gives_no_lines():
    diff = """\
diff --git a/a.py b/a.py
index 1..2 100644
--- a/a.py
+++ b/a.py
@@ -4,3 +3,0 @@ def f():
-x
-y
-z
"""
    assert changed_lines(diff) == {"a.py": []}  # known limit: deleted-only changes are invisible


def test_hunk_with_zero_new_count():
    diff = """\
diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1 +0,0 @@
-gone
"""
    assert changed_lines(diff) == {"a.py": []}


def test_pure_rename_has_no_lines():
    diff = """\
diff --git a/shop/old_name.py b/shop/new_name.py
similarity index 100%
rename from shop/old_name.py
rename to shop/new_name.py
"""
    assert changed_lines(diff) == {"shop/new_name.py": []}


def test_rename_with_changes_uses_the_new_path():
    diff = """\
diff --git a/shop/old_name.py b/shop/new_name.py
similarity index 90%
rename from shop/old_name.py
rename to shop/new_name.py
index 1..2 100644
--- a/shop/old_name.py
+++ b/shop/new_name.py
@@ -1,2 +1,2 @@
 keep
-old
+new
"""
    assert changed_lines(diff) == {"shop/new_name.py": [2]}


def test_no_newline_at_end_of_file_markers():
    diff = """\
diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1,2 @@
 first
-last
\\ No newline at end of file
+last()
\\ No newline at end of file
"""
    assert changed_lines(diff) == {"a.py": [2]}


def test_content_lines_that_look_like_file_headers():
    # Added content "++ x" and removed content "-- y" show up as "+++ x" and "--- y" inside the hunk.
    diff = """\
diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,3 +1,3 @@
 a
---- y
++++ x
 b
"""
    assert changed_lines(diff) == {"a.py": [2]}


def test_crlf_line_endings():
    diff = TWO_FILES.replace("\n", "\r\n")
    assert changed_lines(diff) == changed_lines(TWO_FILES)


def test_binary_file_is_listed_with_no_lines():
    diff = """\
diff --git a/img/logo.png b/img/logo.png
new file mode 100644
index 0000000..6666666
Binary files /dev/null and b/img/logo.png differ
"""
    assert changed_lines(diff) == {"img/logo.png": []}


def test_mode_change_only():
    diff = """\
diff --git a/run.py b/run.py
old mode 100644
new mode 100755
"""
    assert changed_lines(diff) == {"run.py": []}


def test_mode_change_only_with_spaces_in_path():
    diff = """\
diff --git a/my scripts/run me.py b/my scripts/run me.py
old mode 100644
new mode 100755
"""
    assert changed_lines(diff) == {"my scripts/run me.py": []}


def test_path_with_spaces():
    diff = """\
diff --git a/my dir/a b.py b/my dir/a b.py
--- a/my dir/a b.py
+++ b/my dir/a b.py
@@ -1 +1,2 @@
 x
+y
"""
    assert changed_lines(diff) == {"my dir/a b.py": [2]}


def test_quoted_non_ascii_path():
    diff = """\
diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"
--- "a/caf\\303\\251.py"
+++ "b/caf\\303\\251.py"
@@ -1 +1 @@
-a
+b
"""
    assert changed_lines(diff) == {"café.py": [1]}


def test_empty_context_line_without_leading_space():
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,4 @@\n x\n\n+new\n y\n"
    assert changed_lines(diff) == {"a.py": [3]}


def test_empty_diff():
    assert changed_lines("") == {}


def test_bad_hunk_header_is_an_error():
    with pytest.raises(DiffParseError, match="Bad hunk header"):
        changed_lines("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ nonsense @@\n+x\n")


def test_truncated_hunk_is_an_error():
    with pytest.raises(DiffParseError, match="middle of a hunk"):
        changed_lines("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n a\n")


def test_unexpected_line_in_hunk_is_an_error():
    with pytest.raises(DiffParseError, match="Unexpected line"):
        changed_lines("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n a\n?? b\n")
