"""Offline self-test for Solo Lobby's pure logic.

Runs with no Qt and no Windows calls - version compare, the firewall commands,
the fixed cut length and bundled font, the problem-report body and images, and the hotkey
helpers. Run:  py selftest.py
"""
import sys
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import solo_lobby as sl

_checks = 0
_fails = []


def check(label, got, want):
    global _checks
    _checks += 1
    ok = got == want
    print(f"    {'PASS' if ok else 'FAIL'}  {label:<52} got={got!r} want={want!r}")
    if not ok:
        _fails.append(label)


def case_version_compare():
    print("\nCASE: version compare")
    check("plain parse", sl.parse_version("1.2.3"), (1, 2, 3))
    check("missing parts fill with zero", sl.parse_version("2"), (2, 0, 0))
    check("a v prefix is ignored", sl.parse_version("v1.4"), (1, 4, 0))
    check("a suffix is dropped", sl.parse_version("1.2.0-beta"), (1, 2, 0))
    check("empty is zeroes", sl.parse_version(""), (0, 0, 0))
    check("a higher patch is newer", sl.is_newer("1.0.0", "1.0.1"), True)
    check("a higher minor is newer", sl.is_newer("1.0.9", "1.1.0"), True)
    check("the same version is not newer", sl.is_newer("1.2.3", "1.2.3"), False)
    check("an older version is not newer", sl.is_newer("2.0.0", "1.9.9"), False)


def case_firewall_commands():
    print("\nCASE: firewall commands (UDP-only)")
    out = sl.fw_create_args(r"D:\Games\RDR2.exe", "out")
    inn = sl.fw_create_args(r"D:\Games\RDR2.exe", "in")
    check("the block is UDP ONLY (keeps the server link alive)",
          "protocol=UDP" in out, True)
    check("it is a block rule", "action=block" in out, True)
    check("it is created disabled, switched on for the cut",
          "enable=no" in out, True)
    check("outbound rule says dir=out", "dir=out" in out, True)
    check("inbound rule says dir=in", "dir=in" in inn, True)
    check("the exe path is quoted as one argument",
          'program="D:\\Games\\RDR2.exe"' in out, True)
    check("enable turns the rule on", "enable=yes" in sl.fw_enable_args("out", True), True)
    check("disable turns it off", "enable=no" in sl.fw_enable_args("out", False), True)
    check("out and in have distinct rule names",
          sl.fw_rule_name("out") != sl.fw_rule_name("in"), True)
    check("delete targets the rule by name",
          sl.fw_rule_name("out") in sl.fw_delete_args("out"), True)


def case_cut_length():
    print("\nCASE: cut length")
    check("the cut is fixed at 12s", sl.CUT_SECONDS, 12)
    check("deep solo is gone", hasattr(sl, "deep_seconds"), False)
    import os as _os, json as _json
    for f in ("BebasNeue-Regular.ttf", "Inter-Regular.ttf", "Cairo-Regular.ttf", "Inter-OFL.txt", "Cairo-OFL.txt"):
        check(f"font file {f} is bundled", _os.path.exists(_os.path.join("assets", "fonts", f)), True)
    en = _json.load(open(_os.path.join("assets", "i18n", "en.json"), encoding="utf-8"))
    ar = _json.load(open(_os.path.join("assets", "i18n", "ar.json"), encoding="utf-8"))
    check("en and ar have the same keys", sorted(en) == sorted(ar), True)
    check("no long dashes in the UI text",
          any("—" in v for v in list(en.values()) + list(ar.values())), False)
    check("Arabic-Indic digits", sl.ar_num("12:05"), "١٢:٠٥")
    check("Arabic minutes word (5)", sl.ar_minutes(5), "دقائق")
    check("Arabic minutes word (15)", sl.ar_minutes(15), "دقيقة")
    check("Latin runs are isolated", sl.isolate_latin("بـ Rockstar."),
          "بـ ⁨Rockstar.⁩")
    sl.load_strings(_os.path.join("assets", "i18n"))
    sl.LANG = "ar"
    check("tr fills values in Arabic", sl.tr("footer.available", v="1.5.1"),
          "تحديث جديد ⁨v1.5.1⁩")
    sl.LANG = "en"
    check("tr in English", sl.tr("solo.working", n=7), "DROPPING PLAYERS… 7")
    check("the font's license ships with it", __import__("os").path.exists(
        __import__("os").path.join("assets", "fonts", "BebasNeue-OFL.txt")), True)


def case_report_body():
    print("\nCASE: problem report body")
    b = sl.report_body("it crashed on block", "1.1.0", "Windows-11", "block", True, True)
    check("the user's description is included", "it crashed on block" in b, True)
    check("the version is tagged", "v1.1.0" in b, True)
    check("the method is tagged", "method=block" in b, True)
    check("admin state is tagged", "non-admin" not in b, True)
    check("detection is tagged", "RDR2 detected" in b, True)
    check("non-admin shows when not admin",
          "non-admin" in sl.report_body("x", "1", "w", "block", False, True), True)
    check("not-detected shows when the game is missing",
          "not detected" in sl.report_body("x", "1", "w", "block", True, False), True)
    huge = sl.report_body("z" * 5000, "1.1.0", "w", "block", False, False)
    check("a huge description is capped under Discord's 2000 limit",
          len(huge) < 2000, True)


def case_report_images():
    print("\nCASE: report with images (multipart body)")
    imgs = [("image-1.png", b"\x89PNGfake", "image/png"),
            ("image-2.jpg", b"\xff\xd8fake", "image/jpeg")]
    body = sl.build_multipart("hello", imgs, "BOUND")
    check("the text goes in a 'content' field",
          b'name="content"' in body and b"hello" in body, True)
    check("each image is its own 'file' part",
          body.count(b'name="file"'), 2)
    check("image names are the neutral ones",
          b'filename="image-1.png"' in body and b'filename="image-2.jpg"' in body, True)
    check("each part carries its type",
          b"Content-Type: image/png" in body and b"Content-Type: image/jpeg" in body, True)
    check("the raw image bytes are inside", b"\x89PNGfake" in body, True)
    check("the body is properly closed", body.rstrip().endswith(b"--BOUND--"), True)
    check("text only: no file parts",
          sl.build_multipart("x", [], "B").count(b'name="file"'), 0)
    check("at most 3 images per report", sl.MAX_IMAGES, 3)
    withlog = sl.build_multipart("x", [], "B", b"line one\nline two")
    check("the log goes in its own 'log' part",
          b'name="log"; filename="solo-lobby-log.txt"' in withlog, True)
    check("the log is sent as plain text",
          b"Content-Type: text/plain; charset=utf-8\r\n\r\nline one" in withlog, True)
    check("no log, no log part", b'name="log"' in sl.build_multipart("x", [], "B"), False)


def case_recorded_hotkey():
    print("\nCASE: recorded hotkey")
    check("F6 is named F6", sl.vk_name(0x75), "F6")
    check("letters are named", sl.vk_name(0x53), "S")
    check("Page Up is named", sl.vk_name(0x21), "Page Up")
    check("numpad keys are named", sl.vk_name(0x63), "Num 3")
    check("F-keys may be used alone", sl.hotkey_check(0x75, False, False, False), "")
    check("Insert may be used alone", sl.hotkey_check(0x2D, False, False, False), "")
    check("a plain W is refused (it would block walking)",
          sl.hotkey_check(0x57, False, False, False) != "", True)
    check("W with Ctrl is fine", sl.hotkey_check(0x57, True, False, False), "")
    check("S with Shift+Alt is fine", sl.hotkey_check(0x53, False, True, True), "")
    check("a modifier on its own is refused", sl.hotkey_check(0x11, True, False, False) != "", True)
    check("Space alone is refused", sl.hotkey_check(0x20, False, False, False) != "", True)


def case_suggestion():
    print("\nCASE: report or suggest")
    check("a problem keeps its heading",
          "problem report" in sl.report_body("x", "1", "w", "block", True, True), True)
    check("a suggestion is labelled as one",
          "Solo Lobby suggestion" in sl.report_body("x", "1", "w", "block", True, True,
                                                    "suggestion"), True)


def case_release_notes():
    print("\nCASE: release notes")
    check("a list is kept as lines", sl.release_notes(["One", "Two"]), ["One", "Two"])
    check("text is split per line, bullets dropped",
          sl.release_notes("- Faster\n* Fixed crash\n\n• New logo"),
          ["Faster", "Fixed crash", "New logo"])
    check("empty or missing notes give nothing", sl.release_notes(None), [])
    check("blank entries are skipped", sl.release_notes(["", "  ", "Real"]), ["Real"])
    check("very long lists are capped", len(sl.release_notes([str(i) for i in range(50)])), 12)


def case_self_update_rules():
    print("\nCASE: self-update safety rules")
    rel = "https://github.com/iMansoor/solo-lobby/releases/download/v1.2.0/SoloLobby.exe"
    check("our own GitHub release download is allowed", sl.exe_url_allowed(rel, False), True)
    check("any other website is refused",
          sl.exe_url_allowed("https://evil.example/SoloLobby.exe", False), False)
    check("another GitHub repo is refused",
          sl.exe_url_allowed("https://github.com/someone/else/releases/download/v1/SoloLobby.exe",
                             False), False)
    check("a local file is refused normally",
          sl.exe_url_allowed("file:///C:/x/SoloLobby.exe", False), False)
    check("a local file is allowed only while testing",
          sl.exe_url_allowed("file:///C:/x/SoloLobby.exe", True), True)
    check("SoloLobby.exe counts as a copy", sl.is_duplicate_name("SoloLobby.exe"), True)
    check("SoloLobby (1).exe counts as a copy", sl.is_duplicate_name("SoloLobby (1).exe"), True)
    check("SoloLobby(2).exe counts as a copy", sl.is_duplicate_name("SoloLobby(2).exe"), True)
    check("other programs never count", sl.is_duplicate_name("SoloLobbyHelper.exe"), False)
    check("non-exe files never count", sl.is_duplicate_name("SoloLobby.txt"), False)


def case_log_scrubbing():
    print("\nCASE: personal info is removed from the log")
    home, user, pc = r"C:\Users\Sam", "Sam", "SAMS-PC"
    line = (r"error in C:\Users\Sam\AppData\Local\Temp\_MEI1\x.py "
            r"| user Sam on SAMS-PC | game D:\Games\RDR2.exe")
    out = sl.scrub(line, home, user, pc)
    check("the user folder becomes %USERPROFILE%", "%USERPROFILE%\\AppData" in out, True)
    check("the username is removed", "Sam" in out.replace("%USERPROFILE%", ""), False)
    check("the PC name is removed", "SAMS-PC" in out, False)
    check("tags show what was removed", "<user>" in out and "<pc>" in out, True)
    check("non-personal paths are kept", r"D:\Games\RDR2.exe" in out, True)
    check("forward-slash paths are covered too",
          sl.scrub("C:/Users/Sam/AppData", home, user, pc), "%USERPROFILE%/AppData")
    check("matching ignores upper/lower case",
          "<user>" in sl.scrub("by SAM today", "", "Sam", ""), True)
    check("a name inside another word is left alone",
          sl.scrub("Samsung driver", "", "Sam", ""), "Samsung driver")


def case_hotkey_helpers():
    print("\nCASE: hotkey helpers")
    base = sl.MOD_NOREPEAT
    check("no modifiers is just no-repeat",
          sl.hotkey_mods(False, False, False), base)
    check("ctrl sets the control bit",
          sl.hotkey_mods(True, False, False), base | sl.MOD_CONTROL)
    check("all three combine",
          sl.hotkey_mods(True, True, True),
          base | sl.MOD_CONTROL | sl.MOD_ALT | sl.MOD_SHIFT)
    check("a plain key reads back", sl.hotkey_text("F6", False, False, False), "F6")
    check("modifiers are spelled out",
          sl.hotkey_text("F6", True, True, False), "Ctrl+Alt+F6")
    check("no key reads as None", sl.hotkey_text("", False, False, False), "None")
    check("F6 maps to its VK", sl.VK_KEYS["F6"], 0x75)


def main():
    print("Solo Lobby - offline self test")
    print("=" * 66)
    for case in (case_version_compare, case_firewall_commands, case_cut_length,
                 case_report_body, case_report_images, case_release_notes,
                 case_recorded_hotkey, case_suggestion,
                 case_self_update_rules,
                 case_log_scrubbing,
                 case_hotkey_helpers):
        case()
    print("\n" + "=" * 66)
    if _fails:
        print(f"{len(_fails)} of {_checks} checks FAILED:")
        for f in _fails:
            print("   -", f)
        return 1
    print(f"all {_checks} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
