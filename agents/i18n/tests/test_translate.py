"""Offline tests for translate.py (gtx is stubbed — no network).

Run: python3 -m unittest discover -s agents/i18n/tests
"""
import io, json, os, sys, tempfile, unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import translate as T  # noqa: E402


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def fake_batch(texts, sl, tl, timeout, retries):
    return [fake_one(t, sl, tl, timeout, retries) for t in texts]


def fake_one(text, sl, tl, timeout, retries):
    # Mimic a French-style translation that introduces lone apostrophes.
    table = {"Delete {0}?": "Supprimer l'élément {0} ?",
             "Don't panic": "N'ayez pas peur",
             "Hello": "Bonjour"}
    return table.get(text, f"[{tl}] {text}")


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def run_main(args):
    buf = io.StringIO()
    with mock.patch.object(T, "gtx_translate_batch", fake_batch), \
            mock.patch.object(T, "gtx_translate", fake_one), \
            mock.patch.object(sys, "argv", ["translate.py"] + args), \
            redirect_stdout(buf):
        T.main()
    return buf.getvalue()


class JavaNamingTest(unittest.TestCase):
    def test_suffixes(self):
        self.assertEqual(T.java_locale_suffix("pt-BR"), "pt_BR")
        self.assertEqual(T.java_locale_suffix("fr-CA"), "fr_CA")
        self.assertEqual(T.java_locale_suffix("zh-CN"), "zh_CN")
        self.assertEqual(T.java_locale_suffix("es"), "es")
        self.assertIsNone(T.java_locale_suffix("mni-Mtei"))
        self.assertIsNone(T.java_locale_suffix("ms-Arab"))

    def test_script_subtags_skipped_or_mapped(self):
        plan, warns = T.plan_java_targets(
            ["ms", "ms-Arab", "pa", "pa-Arab", "mni-Mtei", "zh-CN"], ["en", "pt-BR"])
        self.assertEqual(plan, [("ms", "ms"), ("pa", "pa"),
                                ("mni-Mtei", "mni"), ("zh-CN", "zh_CN")])
        self.assertEqual(len(warns), 3)
        self.assertTrue(any("ms-Arab" in w and w.startswith("skip") for w in warns))
        self.assertTrue(any("mni-Mtei" in w and w.startswith("map") for w in warns))

    def test_detect_naming(self):
        with tempfile.TemporaryDirectory() as d:
            res = os.path.join(d, "src", "main", "resources")
            os.makedirs(res)
            self.assertEqual(T.detect_properties_naming(res), "java")
            front = os.path.join(d, "web", "public", "locales")
            os.makedirs(front)
            write(os.path.join(d, "web", "package.json"), "{}")
            self.assertEqual(T.detect_properties_naming(front), "hyphen")
            self.assertEqual(T.detect_properties_naming(front, "java"), "java")

    def test_java_project_writes_underscore_files(self):
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "pom.xml"), "<project/>")
            res = os.path.join(d, "src", "main", "resources")
            write(os.path.join(res, "messages_en.properties"), "a.hello=Hello\n")
            write(os.path.join(res, "messages_pt_BR.properties"), "a.hello=Olá\n")
            # legacy hyphen file from an older run gets renamed, keeping its values
            write(os.path.join(res, "messages_fr-CA.properties"), "a.hello=Salut\n")
            out = run_main(["--src", res, "--no-cache",
                            "--langs", "fr-CA,zh-CN,ms,ms-Arab,mni-Mtei"])
            files = set(os.listdir(res))
            for f in ("messages_fr_CA.properties", "messages_zh_CN.properties",
                      "messages_ms.properties", "messages_mni.properties"):
                self.assertIn(f, files)
            self.assertFalse(any("-" in f for f in files), files)
            self.assertIn("a.hello=Salut", read(os.path.join(res, "messages_fr_CA.properties")))
            self.assertIn("WARN skip ms-Arab", out)
            self.assertIn("WARN map mni-Mtei", out)

    def test_frontend_properties_keep_hyphens(self):
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "package.json"), "{}")
            loc = os.path.join(d, "public", "locales")
            write(os.path.join(loc, "messages_en.properties"), "x=Don't panic\n")
            write(os.path.join(loc, "messages_pt-BR.properties"), "x=Calma\n")
            run_main(["--src", loc, "--no-cache", "--langs", "fr-CA,zh-CN,ms-Arab"])
            files = set(os.listdir(loc))
            self.assertTrue({"messages_fr-CA.properties", "messages_zh-CN.properties",
                             "messages_ms-Arab.properties"} <= files, files)
            # no MessageFormat rule outside Java bundles
            self.assertIn("x=N'ayez pas peur", read(os.path.join(
                loc, "messages_fr-CA.properties")))

    def test_json_keeps_hyphens(self):
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "en.json"), json.dumps({"a": {"b": "Hello"}}))
            write(os.path.join(d, "pt-BR.json"), json.dumps({"a": {"b": "Olá"}}))
            run_main(["--src", d, "--no-cache", "--langs", "fr-CA,zh-CN"])
            self.assertTrue({"fr-CA.json", "zh-CN.json"} <= set(os.listdir(d)))


class MessageFormatApostropheTest(unittest.TestCase):
    def test_escape_rule(self):
        e = T.messageformat_escape
        self.assertEqual(e("l'élément {0}", "Delete {0}?"), "l''élément {0}")
        self.assertEqual(e("l''élément {0}", "Delete {0}?"), "l''élément {0}")  # idempotent
        self.assertEqual(e("N'ayez pas peur", "Don't panic"), "N'ayez pas peur")
        self.assertEqual(e("N'ayez pas peur", "Don't panic", always=True), "N''ayez pas peur")
        self.assertEqual(e("d'{0,number}", "{0,number} items"), "d''{0,number}")
        self.assertEqual(e("{name} d'ici", "{name} here"), "{name} d'ici")  # not a MF arg

    def _project(self, d, extra=None):
        write(os.path.join(d, "pom.xml"), "<project/>")
        if extra:
            write(os.path.join(d, *extra[0]), extra[1])
        res = os.path.join(d, "src", "main", "resources")
        write(os.path.join(res, "messages_en.properties"),
              "q.delete=Delete {0}?\nq.calm=Don't panic\n")
        write(os.path.join(res, "messages_pt_BR.properties"),
              "q.delete=Excluir {0}?\nq.calm=Calma\n")
        return res

    def test_java_targets_doubled_only_with_placeholders(self):
        with tempfile.TemporaryDirectory() as d:
            res = self._project(d)
            out = run_main(["--src", res, "--no-cache", "--langs", "fr-FR"])
            self.assertIn("alwaysUseMessageFormat=False", out)
            txt = read(os.path.join(res, "messages_fr_FR.properties"))
            self.assertIn("q.delete=Supprimer l''élément {0} ?", txt)
            self.assertIn("q.calm=N'ayez pas peur", txt)

    def test_always_use_message_format_detected(self):
        with tempfile.TemporaryDirectory() as d:
            res = self._project(d, (("src", "main", "resources", "application.properties"),
                                    "spring.messages.always-use-message-format=true\n"))
            self.assertTrue(T.detect_always_use_message_format(res))
            out = run_main(["--src", res, "--no-cache", "--langs", "fr-FR"])
            self.assertIn("alwaysUseMessageFormat=True", out)
            txt = read(os.path.join(res, "messages_fr_FR.properties"))
            self.assertIn("q.calm=N''ayez pas peur", txt)

    def test_java_config_bean_detected(self):
        with tempfile.TemporaryDirectory() as d:
            res = self._project(d, (("src", "main", "java", "I18nConfig.java"),
                                    "ms.setAlwaysUseMessageFormat(true);\n"))
            self.assertTrue(T.detect_always_use_message_format(res))

    def test_rerun_repairs_old_lone_apostrophes(self):
        with tempfile.TemporaryDirectory() as d:
            res = self._project(d)
            write(os.path.join(res, "messages_fr_FR.properties"),
                  "q.delete=Supprimer l'élément {0} ?\nq.calm=N'ayez pas peur\n")
            out = run_main(["--src", res, "--no-cache", "--langs", "fr-FR"])
            self.assertIn("apostrophes fixed", out)
            txt = read(os.path.join(res, "messages_fr_FR.properties"))
            self.assertIn("q.delete=Supprimer l''élément {0} ?", txt)
            self.assertIn("q.calm=N'ayez pas peur", txt)


if __name__ == "__main__":
    unittest.main()
