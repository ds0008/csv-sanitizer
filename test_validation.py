from io import StringIO
import unittest

from validation import Summary, validate_rows


class ValidationTests(unittest.TestCase):
    def test_row_limit_does_not_read_ahead(self):
        source = StringIO('a,b\nbad\n"x\ny",2\nnext,3\n')
        summary = Summary()
        self.assertEqual(list(validate_rows(source, summary, max_rows=2)),
                         [{"a": "x\ny", "b": "2"}])
        self.assertEqual((summary.total_rows, summary.invalid_rows), (2, 1))
        self.assertEqual(source.readline(), "next,3\n")
        source = StringIO("a\n1\n")
        self.assertEqual(list(validate_rows(source, Summary(), max_rows=0)), [])
        self.assertEqual(source.readline(), "1\n")

    def test_cell_limit_before_rules_and_types(self):
        seen = []
        errors = []
        summary = Summary()
        source = StringIO('a,b\n"x\ny",123\néé,02\n')
        rows = validate_rows(source, summary, max_cell_length=2, max_errors=1,
                             on_error=errors.append, rules={"a": seen.append}, types={"b": int})
        self.assertEqual(list(rows), [{"a": "éé", "b": 2}])
        self.assertEqual(seen, ["éé"])
        self.assertEqual([(e["row"], e["column"]) for e in errors], [(2, "a"), (2, "b")])
        self.assertEqual(summary.errors, errors[:1])
        self.assertEqual((summary.invalid_rows, summary.omitted_errors), (1, 1))

    def test_oversized_header_stops_before_data(self):
        source = StringIO("long\nx\n")
        summary = Summary()
        self.assertEqual(list(validate_rows(source, summary, max_cell_length=0)), [])
        self.assertIn("max_cell_length", summary.errors[0]["reason"])
        self.assertEqual(source.readline(), "x\n")

    def test_invalid_limits_before_reading(self):
        for name in ("max_rows", "max_cell_length"):
            for value in (-1, True, 1.5, "2"):
                source = StringIO("a\n")
                with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, name):
                    list(validate_rows(source, Summary(), **{name: value}))
                self.assertEqual(source.tell(), 0)

    def test_lazy_mixed_rows(self):
        source = StringIO('name,age\n"A\nB",12\nC,no\nD,2\n')
        summary = Summary()
        rows = validate_rows(source, summary, required=["name"],
                             rules={"age": lambda x: None if x.isdigit() else "expected digits"})
        self.assertEqual(next(rows), {"name": "A\nB", "age": "12"})
        self.assertEqual(summary.total_rows, 1)
        self.assertEqual(list(rows), [{"name": "D", "age": "2"}])
        self.assertEqual((summary.total_rows, summary.valid_rows, summary.invalid_rows), (3, 2, 1))
        self.assertEqual(summary.errors, [{"row": 4, "column": "age", "reason": "expected digits"}])

    def test_header_errors(self):
        for data in ("", "other\n1\n", "name,name\n1,2\n"):
            with self.subTest(data=data):
                summary = Summary()
                self.assertEqual(list(validate_rows(StringIO(data), summary, required=["name"])), [])
                self.assertEqual(summary.errors[0]["column"], "name")
                self.assertEqual(summary.total_rows, 0)

    def test_case_variants_are_distinct_by_default(self):
        data = StringIO("Name,name\nAlice,Bob\n")
        self.assertEqual(list(validate_rows(data, Summary())), [{"Name": "Alice", "name": "Bob"}])

    def test_casefold_only_affects_duplicate_detection(self):
        data = StringIO("Name,ID\nAlice,3\n")
        rows = validate_rows(data, Summary(), ignore_header_case=True, strict_duplicates=True,
                             required=["Name", "ID"], strict_header_order=True, types={"ID": int})
        self.assertEqual(list(rows), [{"Name": "Alice", "ID": 3}])
        summary = Summary()
        rows = validate_rows(StringIO("Name\nAlice\n"), summary, ignore_header_case=True, required=["name"])
        self.assertEqual(list(rows), [])
        self.assertEqual(summary.errors[0]["reason"], "missing header")

    def test_casefold_reports_all_collisions_before_strict_failure(self):
        data = StringIO('\ufeff"Name",Straße,NAME,STRASSE,name\n1,2,3,4,5\n')
        summary = Summary()
        errors = []
        rows = validate_rows(data, summary, ignore_header_case=True, strict_duplicates=True,
                             max_errors=1, on_error=errors.append)
        with self.assertRaisesRegex(ValueError, "Duplicate CSV headers"):
            next(rows)
        self.assertEqual(data.readline(), "1,2,3,4,5\n")
        self.assertEqual(summary.total_rows, 0)
        self.assertEqual(summary.errors, errors[:1])
        self.assertEqual(summary.omitted_errors, 2)
        self.assertEqual([e["column"] for e in errors], ["NAME", "STRASSE", "name"])
        self.assertIn("'NAME' at column 3 conflicts with 'Name' at column 1", errors[0]["reason"])
        self.assertIn("'Straße' at column 2", errors[1]["reason"])
        self.assertIn("'Name' at column 1", errors[2]["reason"])

    def test_strict_duplicates_is_independent_of_case_folding(self):
        with self.assertRaisesRegex(ValueError, "column 2 conflicts with 'a' at column 1"):
            list(validate_rows(StringIO("a,a\n"), Summary(), strict_duplicates=True, max_errors=0))
        summary = Summary()
        rows = validate_rows(StringIO("a,A\n1,2\n"), summary, ignore_header_case=True)
        self.assertEqual(list(rows), [])
        self.assertEqual(summary.errors[0]["column"], "A")

    def test_empty_input(self):
        summary = Summary()
        self.assertEqual(list(validate_rows(StringIO(""), summary)), [])
        self.assertEqual(summary, Summary())

    def test_bounded_errors_and_full_callback(self):
        source = StringIO('a,b\n1\n2,3,4\n"unfinished')
        summary = Summary()
        errors = []
        self.assertEqual(list(validate_rows(source, summary, max_errors=1, on_error=errors.append)), [])
        self.assertEqual([e["row"] for e in errors], [2, 3, 4])
        self.assertEqual(summary.invalid_rows, 3)
        self.assertEqual(len(summary.errors), 1)
        self.assertEqual(summary.omitted_errors, 2)

    def test_multiple_errors_count_one_invalid_row(self):
        summary = Summary()
        rules = {"a": lambda _: "bad a", "b": lambda _: "bad b"}
        self.assertEqual(list(validate_rows(StringIO("a,b\n1,2\n"), summary, rules=rules)), [])
        self.assertEqual(summary.invalid_rows, 1)
        self.assertEqual(len(summary.errors), 2)

    def test_normalization_before_rules_and_types(self):
        schema = {"name": {"strip": True, "lowercase": True, "default": "Guest"},
                  "age": {"default": "0"}}
        seen = []
        stream = StringIO("name,age,note\n ÉVA ,3, a \n  ,, b \n")
        rows = list(validate_rows(stream, Summary(), normalizers=schema,
                                  rules={"name": seen.append}, types={"age": int}))
        self.assertEqual(seen, ["éva", "guest"])
        self.assertEqual(rows, [dict(name="éva", age=3, note=" a "),
                                dict(name="guest", age=0, note=" b ")])

    def test_skip_preserves_physical_line_numbers(self):
        stream = StringIO('a,b\n\n , \n" x\ny ", 1 \nz,bad\n\n')
        summary = Summary()
        rows = list(validate_rows(stream, summary, strip_cells=True, skip_empty_rows=True,
                                  types={"b": int}))
        self.assertEqual(rows, [{"a": "x\ny", "b": 1}])
        self.assertEqual(summary.errors[0]["row"], 6)
        self.assertEqual((summary.total_rows, summary.invalid_rows), (2, 1))

    def test_skipped_rows_consume_limit_and_do_not_receive_defaults(self):
        stream = StringIO("a\n\nnext\n")
        summary = Summary()
        rows = validate_rows(stream, summary, skip_empty_rows=True, max_rows=1,
                             normalizers={"a": {"default": "x"}})
        self.assertEqual(list(rows), [])
        self.assertEqual(summary.total_rows, 0)
        self.assertEqual(stream.readline(), "next\n")

    def test_limits_before_normalization(self):
        summary = Summary()
        rows = validate_rows(StringIO("a\n   \n x \n"), summary, strip_cells=True,
                             skip_empty_rows=True, max_cell_length=2)
        self.assertEqual(list(rows), [])
        self.assertEqual(summary.invalid_rows, 2)

    def test_defaults_preserve_spaces_and_blank_line_error(self):
        summary = Summary()
        rows = list(validate_rows(StringIO(" a \n X \n\n"), summary))
        self.assertEqual(rows, [{" a ": " X "}])
        self.assertEqual(summary.errors[0]["row"], 3)

    def test_bad_normalizers_fail_before_reading(self):
        for options in (None, {"trim": True}, {"strip": 1}, {"default": 0}):
            stream = StringIO("a\nx\n")
            with self.assertRaises(ValueError):
                list(validate_rows(stream, Summary(), normalizers={"a": options}))
            self.assertEqual(stream.tell(), 0)

    def test_normalized_column_requires_header(self):
        summary = Summary()
        rows = validate_rows(StringIO("a\nx\n"), summary, normalizers={"b": {"default": "y"}})
        self.assertEqual(list(rows), [])
        self.assertEqual(summary.errors, [{"row": 1, "column": "b", "reason": "missing header"}])
