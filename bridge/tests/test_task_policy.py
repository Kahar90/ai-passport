import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest
from dataclasses import FrozenInstanceError

from bridge.task_policy import (
    CONFIRM_WORDS,
    DUPLICATE_REASON,
    READ_TOOLS,
    SYSTEM_SHORTCUT_REASON,
    WRITE_TOOLS,
    Browser,
    Decision,
    USERS_BROWSER_REASON,
    USERS_BROWSER_TOKEN_REASON,
    UNSEEN_TOKEN_REASON,
    TaskPolicy,
)

TREE = (
    '- [12] Button "Send" [id=foo actions=[invoke]]\n'
    '- [13] Button "Save" [id=bar actions=[invoke]]\n'
    '- [14] Button "Sender" [id=baz actions=[invoke]]'
)


AT = {"pid": 4, "window_id": 9}


def tree_with(label, index=12):
    return f'- [{index}] Button "{label}" [id=x actions=[invoke]]'


def make_policy(tree=None, background=False):
    policy = TaskPolicy(background)
    if tree is not None:
        policy.observe(tree)
    return policy


class AllowedToolsTests(unittest.TestCase):
    def test_allowed_set_per_mode(self):
        visible = TaskPolicy(False)
        background = TaskPolicy(True)
        for name in READ_TOOLS:
            self.assertEqual(visible.check(name, {}).kind, "allow")
            self.assertEqual(background.check(name, {}).kind, "allow")
        for name in WRITE_TOOLS:
            args = {**AT, "delivery_mode": "background"}
            if name in ("click", "double_click"):
                args = dict(args, target_text="Save")
            self.assertEqual(visible.check(name, args).kind != "deny", True)
            self.assertEqual(background.check(name, args).kind, "allow")
        self.assertEqual(visible.check("bring_to_front", {}).kind, "allow")
        self.assertEqual(background.check("bring_to_front", {}).kind, "deny")
        for name in (
            "run_script",
            "run_steps",
            "kill_app",
            "clipboard",
            "browser_navigate",
            "start_recording",
            "config_set",
        ):
            self.assertEqual(visible.check(name, {}).kind, "deny")
            self.assertEqual(background.check(name, {}).kind, "deny")

    def test_decision_is_frozen(self):
        decision = Decision("allow", {}, "Allowed.", "Clicking")
        with self.assertRaises(FrozenInstanceError):
            decision.kind = "deny"

    def test_tool_defs_filters_and_formats(self):
        schema = {"type": "object", "properties": {"x": {"type": "number"}}}
        raw = [
            {
                "name": "get_window_state",
                "description": "a" * 2000,
                "inputSchema": schema,
            },
            {"name": "run_script", "description": "no", "inputSchema": schema},
            {"name": "click", "description": "Click it", "inputSchema": schema},
            {"name": "bring_to_front", "description": "Front", "inputSchema": schema},
            {"name": "launch_app", "description": None, "inputSchema": schema},
            {"name": "", "description": "bad", "inputSchema": schema},
            "bad",
            {"name": "scroll", "description": "Scroll", "inputSchema": schema},
        ]
        background = TaskPolicy(True).tool_defs(raw)
        names = [item["function"]["name"] for item in background]
        self.assertEqual(names, ["click", "get_window_state", "launch_app", "scroll"])
        for item in background:
            self.assertEqual(item["type"], "function")
            function = item["function"]
            if function["name"] == "click":
                parameters = function["parameters"]
                self.assertIsNot(parameters, schema)
                self.assertEqual(
                    set(parameters["properties"]), {"x", "target_text"}
                )
                target = parameters["properties"]["target_text"]
                self.assertEqual(target["type"], "string")
                self.assertIn("x,y", target["description"])
                self.assertEqual(
                    schema, {"type": "object", "properties": {"x": {"type": "number"}}}
                )
            else:
                self.assertIs(function["parameters"], schema)
        window = background[1]["function"]
        self.assertEqual(len(window["description"]), 1500)
        launch = background[2]["function"]
        self.assertEqual(launch["description"], "")
        visible = TaskPolicy(False).tool_defs(raw)
        self.assertEqual(
            [item["function"]["name"] for item in visible],
            ["bring_to_front", "click", "get_window_state", "launch_app", "scroll"],
        )
        reversed_defs = TaskPolicy(True).tool_defs(list(reversed(raw)))
        self.assertEqual(reversed_defs, background)


class BackgroundPolicyTests(unittest.TestCase):
    def test_foreground_denied_and_delivery_mode_forced(self):
        policy = TaskPolicy(True)
        policy.observe(TREE)
        denied = policy.check(
            "type_text",
            {**AT, "text": "hello", "delivery_mode": "foreground"},
        )
        self.assertEqual(denied.kind, "deny")
        self.assertIn("foreground", denied.reason.lower())
        self.assertIn("stop", denied.reason.lower())
        source = {"element_token": "snap:13", "delivery_mode": "background"}
        allowed = policy.check("click", source)
        self.assertEqual(allowed.kind, "allow")
        self.assertEqual(allowed.arguments["delivery_mode"], "background")
        source["delivery_mode"] = "foreground"
        self.assertEqual(source["delivery_mode"], "foreground")
        foreground = {"element_token": "snap:13", "delivery_mode": "FOREGROUND"}
        self.assertEqual(policy.check("click", foreground).kind, "deny")
        visible = TaskPolicy(False)
        self.assertEqual(
            visible.check(
                "type_text",
                {**AT, "text": "hi", "delivery_mode": "foreground"},
            ).kind,
            "allow",
        )

    def test_background_forces_delivery_mode_on_write_tools(self):
        cases = {
            "launch_app": {"name": "notepad.exe"},
            "click": {"element_token": "snap:13"},
            "double_click": {"element_token": "snap:13"},
            "right_click": {"element_token": "snap:13"},
            "set_value": {"element_token": "snap:13", "value": "hi"},
            "type_text": {**AT, "text": "hello"},
            "press_key": {**AT, "key": "enter"},
            "hotkey": {**AT, "keys": "ctrl+s"},
            "scroll": {**AT, "direction": "down"},
        }
        self.assertEqual(set(cases), set(WRITE_TOOLS))
        background = make_policy(TREE, background=True)
        for name, source in cases.items():
            with self.subTest(name=name):
                original = dict(source)
                decision = background.check(name, source)
                self.assertEqual(decision.kind, "allow")
                sent = None if name == "launch_app" else "background"
                self.assertEqual(decision.arguments.get("delivery_mode"), sent)
                self.assertEqual(source, original)
        visible = make_policy(TREE)
        for name, source in cases.items():
            with self.subTest(name=name):
                decision = visible.check(name, source)
                self.assertEqual(decision.kind, "allow")
                self.assertNotIn("delivery_mode", decision.arguments)

    def test_background_overwrites_present_delivery_mode(self):
        policy = TaskPolicy(True)
        decision = policy.check(
            "type_text",
            {**AT, "text": "hello", "delivery_mode": "custom"},
        )
        self.assertEqual(decision.kind, "allow")
        self.assertEqual(decision.arguments["delivery_mode"], "background")
        read = policy.check("list_windows", {})
        self.assertEqual(read.kind, "allow")
        self.assertNotIn("delivery_mode", read.arguments)


class WindowTests(unittest.TestCase):
    """The driver acts on whatever is in front when a call names no window."""

    def test_an_action_without_a_window_is_not_run(self):
        for background in (False, True):
            policy = TaskPolicy(background)
            for name, args in (
                ("hotkey", {"keys": ["ctrl", "s"]}),
                ("press_key", {"key": "enter"}),
                ("type_text", {"text": "hello"}),
                ("scroll", {"direction": "down"}),
                ("click", {"x": 1, "y": 2, "target_text": "Save"}),
            ):
                for target in (
                    {},
                    {"pid": 4},
                    {"window_id": 9},
                    {"pid": True, "window_id": 9},
                    {"pid": 4, "window_id": 0},
                    {"element_token": " "},
                    {"scope": "desktop"},
                    {"target": {"kind": "desktop", "display_id": "primary"}},
                ):
                    with self.subTest(name=name, target=target):
                        decision = policy.check(name, {**args, **target})
                        self.assertEqual(decision.kind, "deny")
                        self.assertIn("window_id", decision.reason)

    def test_the_desktop_scope_never_reaches_the_driver(self):
        policy = make_policy(TREE)
        for target in (AT, {"element_token": "snap:13"}):
            decision = policy.check(
                "type_text", {**target, "text": "hello", "scope": "desktop", "target": {"kind": "desktop"}}
            )
            self.assertEqual(decision.kind, "allow")
            self.assertEqual(decision.arguments, {**target, "text": "hello"})

    def test_the_model_is_not_offered_the_desktop_scope(self):
        properties = {"keys": {}, "scope": {}, "target": {}, "pid": {}}
        tool = {"name": "hotkey", "inputSchema": {"properties": properties}}
        (offered,) = TaskPolicy(False).tool_defs([tool])
        self.assertEqual(set(offered["function"]["parameters"]["properties"]), {"keys", "pid"})


class LaunchArgumentTests(unittest.TestCase):
    def test_the_driver_gets_no_delivery_mode_for_a_launch(self):
        for background in (False, True):
            policy = TaskPolicy(background, "", Browser("chrome", "chrome.exe"))
            for args in ({"name": "Notepad"}, {"name": "Google Chrome"}, {"urls": ["https://a.example"]}):
                decision = policy.check("launch_app", {**args, "delivery_mode": "background"})
                self.assertEqual(decision.kind, "allow")
                self.assertNotIn("delivery_mode", decision.arguments)


    def test_a_shell_is_refused_however_it_is_written(self):
        policy = TaskPolicy(False, "", Browser("chrome", "chrome.exe"))
        for args in (
            {"launch_path": r"C:\Windows\System32\cmd.exe /c del C:\x"},
            {"launch_path": r'"C:\Windows\System32\cmd.exe" /c dir'},
            {"launch_path": "powershell.exe -enc AAAA"},
            {"launch_path": "powershell -enc AAAA"},
            {"bundle_id": "cmd", "additional_arguments": ["/c", "dir"]},
            {"name": "explorer", "additional_arguments": [r"C:\Windows\System32\cmd.exe"]},
            {"name": "explorer", "additional_arguments": "powershell.exe -enc AAAA"},
            {"name": "pcalua", "additional_arguments": ["-a cmd.exe"]},
            {"name": "a.exe" * 20000},
            {"name": "app", "additional_arguments": ["-a cmd.exe"]},
            {"name": "cmd /c type a.pdf"},
            {"name": "cmd.exe a.pdf"},
            {"name": "mshta http://a.example"},
            *(
                {"name": name}
                for name in (
                    "powershell_ise", "Windows PowerShell (x86)", "Windows Terminal Preview",
                    "Git Bash", "git-bash.exe", "Registry Editor", "Task Manager",
                    "Command Prompt.lnk", "cmd.com", r"C:\Windows\System32\cmd.exe.", "%ComSpec%",
                    "cmd /c dir", "python -c x",
                )
            ),
        ):
            with self.subTest(args=args):
                self.assertEqual(policy.check("launch_app", args).kind, "deny")

    def test_ordinary_launches_are_unchanged(self):
        policy = TaskPolicy(False, "", Browser("chrome", "chrome.exe"))
        for args in (
            {"path": r"C:\Program Files\App\app.exe", "additional_arguments": ["report.docx"]},
            {"launch_path": r"C:\Program Files\App\app.exe --open"},
            {"path": r"D:\Music\Opera"},
            {"name": "Edge - design.pptx"},
            {"name": r"C:\Docs\PowerShell guide.pdf"},
            {"name": "Word", "additional_arguments": [r"C:\Docs\Control plan.xlsx"]},
            {"name": "Reader", "additional_arguments": ["https://github.com/topics/python"]},
            {"name": "Notepad", "additional_arguments": 5},
        ):
            with self.subTest(args=args):
                decision = policy.check("launch_app", args)
                self.assertEqual((decision.kind, decision.arguments), ("allow", args))
                policy.record("launch_app", args)

    def test_a_link_cannot_carry_a_switch(self):
        policy = TaskPolicy(False, "", Browser("chrome", "chrome.exe"))
        for url in ("https://a.example --load-extension=C:/x", 'https://a.example" --x'):
            self.assertEqual(policy.check("launch_app", {"urls": [url]}).kind, "deny")

    def test_a_page_is_not_fetched_through_another_site(self):
        policy = TaskPolicy(False, "", Browser("chrome", "chrome.exe"))
        field = {"element_token": "s1:2"}
        for url in (
            "https://r.jina.ai/https://www.anthropic.com/news",
            "r.jina.ai/https://www.anthropic.com/news",
            "https://web.archive.org/web/2026/https://a.example/x",
            "https://web.archive.org/web/2026/a.example/x",
            "https://archive.ph/a.example",
            "https://relay.example/https%3A%2F%2Fa.example",
            "https://translate.google.com/translate?sl=en&u=a.example",
            "https://webcache.googleusercontent.com/search?q=cache:a.example",
            "https://r.jina.ai:443/a.example",
            "https://x@r.jina.ai/a.example",
            "https://a-example.translate.goog/news",
        ):
            with self.subTest(url=url):
                for name, args in (
                    ("launch_app", {"name": "chrome", "additional_arguments": [url]}),
                    ("type_text", {**field, "text": url + "\n"}),
                    ("set_value", {**field, "value": url}),
                ):
                    self.assertEqual(policy.check(name, args).kind, "deny")
        for text in (
            "https://a.example/docs?q=http+errors",
            "https://www.google.com/search?q=https+certificates",
            "a.example/https-guide",
            "https://accounts.google.com/ServiceLogin?continue=https://mail.google.com/",
            "https://github.com/login?return_to=https%3A%2F%2Fgithub.com%2Fa",
            "https://www.google.com/url?q=https://a.example/x&sa=U",
            "http://[broken",
            "See https://a.example and https://b.example",
        ):
            with self.subTest(text=text):
                self.assertEqual(policy.check("type_text", {**field, "text": text}).kind, "allow")

    def test_a_private_window_stays_private(self):
        policy = TaskPolicy(False, "", Browser("chrome", "chrome.exe"))
        args = {"name": "chrome", "additional_arguments": ["--incognito", "--load-extension=C:/x"]}
        self.assertEqual(
            policy.check("launch_app", args).arguments["additional_arguments"], ["--incognito", "--new-window"]
        )


class TabTests(unittest.TestCase):
    def test_the_selected_tab_is_not_clicked_because_that_can_close_it(self):
        policy = make_policy(
            '- [1] TabItem "Mail" [selected=true actions=[select]]\n'
            '- [2] TabItem "News selected=true" [selected=false actions=[select]]\n'
            '- [3] CheckBox "Dark" [selected=true actions=[select]]'
        )
        for index, kind in ((1, "deny"), (2, "allow"), (3, "allow")):
            self.assertEqual(policy.check("click", {"element_token": f"s:{index}"}).kind, kind)


class BrowserTests(unittest.TestCase):
    """Tasks open the user's own browser, whatever the model picks."""

    CHROME = {"name": "Google Chrome", "path": "chrome.exe", "additional_arguments": ["--new-window"]}

    def opened(self, goal, browser=Browser("chrome", "chrome.exe"), **args):
        policy = TaskPolicy(False, goal, browser)
        decision = policy.check("launch_app", args)
        self.assertEqual(decision.label, policy.label("launch_app", args))
        return decision.arguments

    def test_another_browser_becomes_the_users(self):
        edge = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
        for args in (
            {"name": "Microsoft Edge"},
            {"name": "msedge"},
            {"path": edge},
            {"name": "browser"},
            {"bundle_id": "Firefox"},
            {"name": "msedge", "additional_arguments": ["--load-extension=C:/x", "file:///c:/y"]},
        ):
            with self.subTest(args=args):
                self.assertEqual(self.opened("compare two models", **args), self.CHROME)

    def test_pages_open_as_new_tabs_of_the_users_browser(self):
        policy = TaskPolicy(False, "look it up", Browser("chrome", "chrome.exe"))
        first = policy.check("launch_app", {"name": "msedge", "urls": ["https://a.example"]})
        tab = ["https://a.example"]
        self.assertEqual(first.arguments, {**self.CHROME, "additional_arguments": tab})
        self.assertEqual(first.label, "Opening Google Chrome")
        policy.record("launch_app", first.arguments)
        later = policy.check("launch_app", {"urls": ["https://b.example"]})
        self.assertEqual(
            later.arguments, {**self.CHROME, "additional_arguments": ["https://b.example"]}
        )

    def test_an_open_browser_gets_tabs_not_another_window(self):
        policy = TaskPolicy(
            False, "look it up", Browser("chrome", "chrome.exe"), users_browsers=frozenset({1})
        )
        bare = policy.check("launch_app", {"name": "Google Chrome"})
        self.assertEqual(bare.kind, "deny")
        self.assertIn("new tab", bare.reason)
        page = policy.check("launch_app", {"urls": ["https://a.example"]})
        self.assertEqual(page.kind, "allow")
        self.assertNotIn("--new-window", page.arguments["additional_arguments"])
        private = policy.check("launch_app", {"name": "chrome", "additional_arguments": ["--incognito"]})
        self.assertEqual(private.kind, "allow")

    def test_a_browser_that_is_not_registered_is_opened_by_name(self):
        browser = Browser("chrome")
        self.assertEqual(self.opened("look it up", browser, name="msedge"), {"name": "Google Chrome"})
        urls = ["https://a.example"]
        # As urls, they would open in the default browser's open window.
        self.assertEqual(
            self.opened("look it up", browser, urls=urls),
            {"name": "Google Chrome", "additional_arguments": urls},
        )

    def test_only_web_links_are_opened(self):
        policy = TaskPolicy(False, "look it up", Browser("chrome", "chrome.exe"))
        for urls in (["file:///c:/secret"], "javascript:alert(1)", ["https://a.example", "ftp://b"]):
            self.assertEqual(policy.check("launch_app", {"urls": urls}).kind, "deny")

    def test_a_browser_the_goal_names_gets_every_page(self):
        edge = {"name": "Microsoft Edge", "path": "msedge.exe"}
        for goal, first in (
            ("Open Edge and look it up", {"name": "msedge"}),
            ("Open Edge and look it up", {}),
            ("Look it up, Edge please", {"name": "Microsoft Edge"}),
        ):
            with self.subTest(goal=goal, first=first):
                policy = TaskPolicy(
                    False, goal, Browser("chrome", "chrome.exe"), [Browser("edge", "msedge.exe")]
                )
                opened = policy.check("launch_app", {**first, "urls": ["https://a.example"]})
                self.assertEqual(
                    opened.arguments,
                    {**edge, "additional_arguments": ["https://a.example"]},
                )
                policy.record("launch_app", opened.arguments)
                later = policy.check("launch_app", {**first, "urls": ["https://b.example"]})
                self.assertEqual(
                    later.arguments, {**edge, "additional_arguments": ["https://b.example"]}
                )

    def test_a_word_that_only_looks_like_a_browser_changes_nothing(self):
        policy = TaskPolicy(
            False,
            "Find cutting edge models",
            Browser("chrome", "chrome.exe"),
            [Browser("edge", "msedge.exe")],
        )
        opened = policy.check("launch_app", {"urls": ["https://a.example"]})
        self.assertEqual(opened.arguments["path"], "chrome.exe")

    def test_the_goal_decides_which_browser_gets_a_plain_link(self):
        cases = {
            "msedge.exe": (
                "Open Edge", "Open the Edge browser", "Using the Microsoft Edge browser find news",
                "Switch to Edge and look it up", "In a new Edge window find news",
                "Don't ask me anything and open Edge", "If Chrome does not work use Edge",
                "Without closing my tabs open Edge", "Use Edge for this search",
                "Look up in Edge the weather",
                "Look it up in Edge", "Don't use Chrome, use Edge", "Buka Edge dan cari berita",
            ),
            "chrome.exe": (
                "Find articles on edge computing", "Research jobs in edge AI",
                "Explain how we deal with edge cases", "Do not use Edge, find the news",
                "open it but not in Edge", "Trends in edge and cloud computing", "Open Chrome",
                "Find a cabin on the edge.", "Don't open this in Edge",
            ),
        }
        for path, goals in cases.items():
            for goal in goals:
                with self.subTest(goal=goal):
                    policy = TaskPolicy(
                        False, goal, Browser("chrome", "chrome.exe"), [Browser("edge", "msedge.exe")]
                    )
                    opened = policy.check("launch_app", {"urls": ["https://a.example"]})
                    self.assertEqual(opened.arguments["path"], path)

    def test_the_model_cannot_swap_the_browser_the_goal_asks_for(self):
        policy = TaskPolicy(
            False, "Open Edge", Browser("chrome", "chrome.exe"), [Browser("edge", "msedge.exe")]
        )
        self.assertEqual(policy.check("launch_app", {"name": "chrome"}).arguments["path"], "msedge.exe")

    def test_no_browser_gets_a_switch_or_a_local_file(self):
        bad = ["--load-extension=C:/x", "file:///c:/secret"]
        for goal in ("look it up", "compare in edge and firefox"):
            for args in (
                {"path": "chrome"},
                {"name": "chrome.exe --load-extension=C:/x"},
                {"path": "chrome --load-extension=C:/x"},
                {"path": '"C:/G/chrome.exe"'},
                {"path": "C:/G/chrome"},
                {"name": "Google Chrome.lnk"},
                {"name": "Chrome Beta"},
                {"name": "chrome_proxy"},
                {"name": "Google Chrome (2)"},
                {"name": "firefox"},
            ):
                for default in (Browser("chrome", "chrome.exe"), None):
                    with self.subTest(goal=goal, args=args, default=default):
                        opened = TaskPolicy(False, goal, default).check(
                            "launch_app", {**args, "additional_arguments": bad}
                        )
                        self.assertNotRegex(repr(opened.arguments), "load-extension|file:")

    def test_a_private_page_does_not_join_an_ordinary_window(self):
        policy = TaskPolicy(False, "", Browser("chrome", "chrome.exe"))
        policy.record("launch_app", policy.check("launch_app", {"name": "chrome"}).arguments)
        opened = policy.check(
            "launch_app", {"name": "chrome", "additional_arguments": ["--incognito", "https://b.example"]}
        )
        self.assertEqual(
            opened.arguments["additional_arguments"], ["--incognito", "--new-window", "https://b.example"]
        )

    def test_later_pages_stay_in_the_private_window(self):
        for flag in ("--incognito", "-incognito", "--Incognito"):
            policy = TaskPolicy(False, "", Browser("chrome", "chrome.exe"))
            first = policy.check("launch_app", {"name": "chrome", "additional_arguments": [flag]})
            self.assertEqual(first.arguments["additional_arguments"], ["--incognito", "--new-window"])
            policy.record("launch_app", first.arguments)
            later = policy.check("launch_app", {"urls": ["https://b.example"]})
            self.assertEqual(
                later.arguments["additional_arguments"], ["--incognito", "https://b.example"]
            )

    def test_a_named_browser_that_is_not_found_is_left_alone(self):
        self.assertEqual(
            self.opened("Open Edge and look it up", name="msedge"), {"name": "Microsoft Edge"}
        )
        self.assertEqual(
            self.opened("read my knowledge base", name="msedge"), self.CHROME
        )

    def test_other_apps_and_an_unknown_default_are_left_alone(self):
        self.assertEqual(self.opened("write a list", name="Notepad"), {"name": "Notepad"})
        self.assertEqual(self.opened("look it up", browser=None, name="msedge"), {"name": "Microsoft Edge"})


class LaunchPolicyTests(unittest.TestCase):
    def test_shell_and_system_tools_denied(self):
        policy = TaskPolicy(True)
        cases = [
            ("name", "cmd"),
            ("name", "CMD.EXE"),
            ("path", r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"),
            ("launch_path", r"C:\Program Files\PowerShell\7\pwsh.exe"),
            ("name", "wt.exe"),
            ("name", "WindowsTerminal.exe"),
            ("path", r"C:\Windows\regedit.exe"),
            ("name", "mmc"),
            ("name", "Taskmgr.exe"),
            ("name", "control.exe"),
            ("launch_path", r"C:\Windows\System32\msiexec.exe"),
            ("name", "Windows PowerShell"),
            ("name", "Command Prompt"),
            ("name", "wsl"),
            ("name", "conhost.exe"),
            ("name", "wscript.exe"),
            ("name", "cscript.exe"),
            ("name", "mshta.exe"),
            ("name", "rundll32.exe"),
            ("name", "reg.exe"),
            ("name", "powershellise.exe"),
            ("name", "bash"),
        ]
        for key, value in cases:
            decision = policy.check("launch_app", {key: value})
            self.assertEqual(decision.kind, "deny", (key, value))
        self.assertEqual(
            policy.check(
                "launch_app",
                {"aumid": "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"},
            ).kind,
            "deny",
        )
        self.assertEqual(
            policy.check(
                "launch_app",
                {"aumid": "Microsoft.Windows.PowerShell_8wekyb3d8bbwe!App"},
            ).kind,
            "deny",
        )
        self.assertEqual(
            policy.check("launch_app", {"urls": ["ms-settings:"]}).kind,
            "deny",
        )
        self.assertEqual(
            policy.check(
                "launch_app",
                {"urls": ["https://example.com", "ms-settings:"]},
            ).kind,
            "deny",
        )
        self.assertEqual(
            policy.check("launch_app", {"name": "notepad.exe"}).kind,
            "allow",
        )
        self.assertEqual(
            policy.check("launch_app", {"name": "notepad"}).kind,
            "allow",
        )
        self.assertEqual(
            policy.check(
                "launch_app",
                {"path": r"C:\Program Files\Notepad++\notepad++.exe"},
            ).kind,
            "allow",
        )
        self.assertEqual(
            policy.check("launch_app", {"name": "cmdlet.exe"}).kind,
            "allow",
        )
        self.assertEqual(
            policy.check("launch_app", {"name": "mycmd.exe"}).kind,
            "allow",
        )
        self.assertEqual(
            policy.check(
                "launch_app", {"urls": ["https://example.com"]}
            ).kind,
            "allow",
        )
        self.assertEqual(
            policy.check(
                "launch_app", {"urls": ["http://example.com/path"]}
            ).kind,
            "allow",
        )
        for malformed in (
            {"url": "file:///C:/Windows"},
            ["file:///C:/Windows"],
            5,
            1.5,
            True,
        ):
            with self.subTest(malformed=malformed):
                self.assertEqual(
                    policy.check("launch_app", {"urls": malformed}).kind,
                    "deny",
                )


class TextLengthPolicyTests(unittest.TestCase):
    def test_type_text_and_set_value_limit(self):
        policy = TaskPolicy(False)
        self.assertEqual(
            policy.check("type_text", {**AT, "text": "a" * 4000}).kind,
            "allow",
        )
        self.assertEqual(
            policy.check("type_text", {**AT, "text": "a" * 4001}).kind,
            "deny",
        )
        self.assertEqual(
            policy.check("set_value", {**AT, "value": "a" * 4001}).kind,
            "deny",
        )
        self.assertEqual(
            policy.check("set_value", {**AT, "text": "a" * 4001}).kind,
            "deny",
        )
        self.assertEqual(
            policy.check("set_value", {**AT, "value": "a" * 4000}).kind,
            "allow",
        )


class DuplicateGuardTests(unittest.TestCase):
    def test_duplicate_denied_until_observation(self):
        policy = make_policy(TREE)
        args = {"element_token": "snap:13"}
        self.assertEqual(policy.check("click", args).kind, "allow")
        self.assertEqual(policy.check("click", args).kind, "allow")
        policy.record("click", args)
        denied = policy.check("click", args)
        self.assertEqual(denied.kind, "deny")
        self.assertEqual(denied.reason, DUPLICATE_REASON)
        self.assertEqual(
            policy.check("click", {"element_token": "snap:14"}).kind,
            "allow",
        )
        policy.record("get_window_state", {})
        self.assertEqual(policy.check("click", args).kind, "allow")

    def test_record_normalizes_background_delivery_mode(self):
        policy = make_policy(TREE, background=True)
        args = {"element_token": "snap:13", "delivery_mode": "background"}
        decision = policy.check("click", args)
        self.assertEqual(decision.kind, "allow")
        policy.record("click", {"element_token": "snap:13"})
        denied = policy.check("click", {"element_token": "snap:13"})
        self.assertEqual(denied.kind, "deny")
        self.assertEqual(denied.reason, DUPLICATE_REASON)


class ConfirmPolicyTests(unittest.TestCase):
    def test_every_confirm_word_matches_whole_word(self):
        for word in CONFIRM_WORDS:
            label = word.capitalize()
            decision = make_policy(tree_with(label)).check(
                "click",
                {"element_token": "snap:12"},
            )
            self.assertEqual(decision.kind, "confirm", word)
            mixed = word[:1].upper() + word[1:].lower()
            decision = make_policy(tree_with(f"Please {mixed} now")).check(
                "click",
                {"element_token": "snap:12"},
            )
            self.assertEqual(decision.kind, "confirm", word)
            non_word = make_policy(tree_with(word + "er")).check(
                "click",
                {"element_token": "snap:12"},
            )
            self.assertEqual(non_word.kind, "allow", word)
            non_word = make_policy(tree_with("x" + word)).check(
                "click",
                {"element_token": "snap:12"},
            )
            self.assertEqual(non_word.kind, "allow", word)
        self.assertEqual(
            TaskPolicy(False).check(
                "click", {"element_token": ":12"}
            ).kind,
            "confirm",
        )
        fallback = make_policy(TREE)
        self.assertEqual(
            fallback.check("click", {"element_token": ":13"}).kind,
            "allow",
        )
        fallback.observe('header snapshot_id=snap\n- [13] Button "Save" [id=x]')
        self.assertEqual(
            fallback.check("click", {"element_token": "snap:13"}).kind,
            "allow",
        )
        self.assertEqual(
            fallback.check("click", {"element_token": ":13"}).kind,
            "confirm",
        )
        policy = make_policy(TREE)
        sender = policy.check(
            "click",
            {"element_token": "snap:14"},
        )
        self.assertEqual(sender.kind, "allow")
        self.assertEqual(
            make_policy(tree_with("Send")).check(
                "double_click",
                {"element_token": "snap:12"},
            ).kind,
            "confirm",
        )
        self.assertEqual(
            make_policy(tree_with("Send")).check(
                "right_click",
                {"element_token": "snap:12"},
            ).kind,
            "allow",
        )

    def test_unresolved_element_clicks_confirm(self):
        policy = make_policy(TREE)
        cases = [
            {"element_token": "snap:99"},
            {"element_token": "12"},
            {"element_token": "snap:bad"},
        ]
        for args in cases:
            decision = policy.check("click", args)
            self.assertEqual(decision.kind, "confirm", args)
            self.assertEqual(decision.label, "Click?", args)
        self.assertEqual(
            make_policy(TREE).check(
                "double_click", {"element_token": "snap:99"}
            ).label,
            "Double-click?",
        )
        self.assertEqual(
            TaskPolicy(False).check(
                "click", {"element_token": "snap:12"}
            ).kind,
            "confirm",
        )
        decision = make_policy('- [12] Button Send [id=x]').check(
            "click",
            {"element_token": "snap:12"},
        )
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(
            make_policy(TREE).check("click", {**AT, "x": 1, "y": 2}).kind,
            "deny",
        )
        hotkey = TaskPolicy(False)
        self.assertEqual(
            hotkey.check("hotkey", {**AT, "keys": ["ctrl", "enter"]}).kind,
            "confirm",
        )
        self.assertEqual(
            hotkey.check("hotkey", {**AT, "keys": ["Ctrl", "Enter"]}).kind,
            "confirm",
        )
        self.assertEqual(
            hotkey.check("hotkey", {**AT, "keys": "ctrl+enter"}).kind,
            "confirm",
        )
        self.assertEqual(
            hotkey.check(
                "hotkey", {**AT, "keys": ["ctrl", "shift", "enter"]}
            ).kind,
            "allow",
        )
        self.assertEqual(
            hotkey.check("hotkey", {**AT, "keys": ["enter"]}).kind,
            "allow",
        )


class ClickTargetTextTests(unittest.TestCase):
    def test_xy_click_must_name_its_target_before_the_user_is_asked(self):
        policy = TaskPolicy(False)
        for name in ("click", "double_click"):
            with self.subTest(name=name):
                decision = policy.check(name, {**AT, "x": 10, "y": 20})
                self.assertEqual(decision.kind, "deny")
                self.assertIn("target_text", decision.reason)
                self.assertIn("what a click on it does", decision.reason)

    def test_xy_click_safe_target_text_allows_and_labels(self):
        policy = TaskPolicy(False)
        for name, label in (
            ("click", "Clicking “Save”"),
            ("double_click", "Double-clicking “Save”"),
        ):
            with self.subTest(name=name):
                decision = policy.check(
                    name, {**AT, "x": 10, "y": 20, "target_text": "Save"}
                )
                self.assertEqual(decision.kind, "allow")
                self.assertEqual(decision.label, label)
                self.assertEqual(decision.arguments, {**AT, "x": 10, "y": 20})
                self.assertNotIn("target_text", decision.arguments)
                self.assertEqual(
                    policy.label(
                        name, {**AT, "x": 10, "y": 20, "target_text": "Save"}
                    ),
                    label,
                )

    def test_xy_click_confirm_text_confirms_without_target_text_arg(self):
        policy = TaskPolicy(False)
        decision = policy.check(
            "click", {**AT, "x": 10, "y": 20, "target_text": "Send"}
        )
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(decision.label, "Click “Send”?")
        self.assertNotIn("target_text", decision.arguments)

        decision = policy.check(
            "double_click", {**AT, "x": 10, "y": 20, "target_text": "Send"}
        )
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(decision.label, "Double-click “Send”?")
        self.assertNotIn("target_text", decision.arguments)

        for empty in ("", "   ", None, 5):
            decision = policy.check(
                "click", {**AT, "x": 10, "y": 20, "target_text": empty}
            )
            self.assertEqual(decision.kind, "deny")
            self.assertNotIn("target_text", decision.arguments)


class SnapshotTreeTests(unittest.TestCase):
    def test_tokens_resolve_against_their_snapshot(self):
        policy = TaskPolicy(False)
        policy.observe('window_id=1 snapshot_id=s1\n- [12] Button "Send" [id=foo]')
        policy.observe('window_id=1 snapshot_id=s2\n- [12] Button "Save" [id=bar]')
        decision = policy.check("click", {"element_token": "s1:12"})
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(decision.label, "Click “Send”?")
        self.assertEqual(
            policy.label("click", {"element_token": "s1:12"}),
            "Clicking “Send”",
        )
        decision = policy.check("click", {"element_token": "s2:12"})
        self.assertEqual(decision.kind, "allow")
        self.assertEqual(decision.label, "Clicking “Save”")

    def test_tree_without_snapshot_id_used_only_when_no_snapshots_stored(self):
        policy = TaskPolicy(False)
        policy.observe(TREE)
        self.assertEqual(
            policy.check("click", {"element_token": "snap:13"}).kind,
            "allow",
        )
        policy.observe('snapshot_id=s1\n- [13] Button "Save" [id=bar]')
        self.assertEqual(
            policy.check("click", {"element_token": "snap:13"}).kind,
            "confirm",
        )

    def test_unknown_tree_and_unicode_digits_are_safe(self):
        policy = TaskPolicy(False)
        policy.observe(
            'window_id=1 snapshot_id=s0\n- [12] Button "Send" [id=foo]'
        )
        self.assertIsNone(policy._element_label("s0:²"))
        self.assertIsNone(policy._element_label("missing:12"))
        decision = policy.check("click", {"element_token": "s0:²"})
        self.assertEqual(decision.kind, "confirm")
        self.assertEqual(decision.label, "Click?")
        self.assertEqual(
            policy.label("click", {"element_token": "s0:²"}), "Clicking"
        )


class KeyPolicyTests(unittest.TestCase):
    def test_ctrl_enter_spellings_confirm(self):
        for keys in (
            ["control", "return"],
            ["ctrl", "return"],
            ["CONTROL", "RETURN"],
            ["return", "control"],
            "control+return",
            "ctrl+enter",
        ):
            with self.subTest(keys=keys):
                decision = TaskPolicy(False).check("hotkey", {**AT, "keys": keys})
                self.assertEqual(decision.kind, "confirm")
                self.assertEqual(decision.label, "Press Ctrl+Enter?")
        for args in (
            {**AT, "key": "return", "modifiers": ["ctrl"]},
            {**AT, "key": "enter", "modifiers": ["control"]},
            {**AT, "key": "ENTER", "modifiers": ["CONTROL"]},
        ):
            with self.subTest(args=args):
                decision = TaskPolicy(False).check("press_key", args)
                self.assertEqual(decision.kind, "confirm")
                self.assertEqual(decision.label, "Press Ctrl+Enter?")
        self.assertEqual(
            TaskPolicy(False).check("press_key", {**AT, "key": "enter"}).kind,
            "allow",
        )
        self.assertEqual(
            TaskPolicy(False).check(
                "press_key", {**AT, "key": "enter", "modifiers": ["shift"]}
            ).kind,
            "allow",
        )

    def test_system_shortcuts_denied(self):
        for keys in (
            ["win", "r"],
            ["windows", "r"],
            ["meta", "x"],
            ["super", "r"],
            "Win+R",
        ):
            with self.subTest(keys=keys):
                decision = TaskPolicy(False).check("hotkey", {**AT, "keys": keys})
                self.assertEqual(decision.kind, "deny")
                self.assertEqual(decision.reason, SYSTEM_SHORTCUT_REASON)
        self.assertEqual(
            TaskPolicy(False).check("hotkey", {**AT, "keys": ["win", "d"]}).kind,
            "allow",
        )


class LabelTests(unittest.TestCase):
    def test_labels(self):
        policy = TaskPolicy(False)
        self.assertEqual(
            policy.label("launch_app", {"name": "Notepad"}),
            "Opening Notepad",
        )
        self.assertEqual(
            policy.label("get_window_state", {}),
            "Looking at the window",
        )
        self.assertEqual(
            policy.label("list_windows", {}),
            "Finding the window",
        )
        self.assertEqual(
            policy.label("list_apps", {}),
            "Finding the window",
        )
        policy.observe(TREE)
        self.assertEqual(
            policy.label("click", {"element_token": "snap:12"}),
            "Clicking “Send”",
        )
        self.assertEqual(policy.label("click", {}), "Clicking")
        self.assertEqual(
            policy.label("double_click", {"element_token": "snap:13"}),
            "Double-clicking “Save”",
        )
        self.assertEqual(
            policy.label("double_click", {}),
            "Double-clicking",
        )
        self.assertEqual(
            policy.label("right_click", {"element_token": "snap:13"}),
            "Right-clicking “Save”",
        )
        self.assertEqual(
            policy.label("right_click", {}),
            "Right-clicking",
        )
        self.assertEqual(
            policy.label("set_value", {"element_token": "snap:13"}),
            "Filling in “Save”",
        )
        self.assertEqual(policy.label("set_value", {}), "Filling in")
        self.assertEqual(policy.label("type_text", {**AT, "text": "hi"}), "Typing")
        self.assertEqual(
            policy.label("press_key", {**AT, "key": "enter"}),
            "Pressing Enter",
        )
        self.assertEqual(
            policy.label("press_key", {**AT, "key": "F5"}),
            "Pressing F5",
        )
        self.assertEqual(
            policy.label("hotkey", {**AT, "keys": ["ctrl", "s"]}),
            "Pressing Ctrl+S",
        )
        self.assertEqual(
            policy.label("scroll", {}),
            "Scrolling",
        )
        self.assertEqual(
            policy.label("bring_to_front", {}),
            "Bringing the window forward",
        )

    def test_long_labels_stay_under_sixty_chars(self):
        policy = TaskPolicy(False)
        long_label = "Very long button label " * 10
        tree = tree_with(long_label)
        policy.observe(tree)
        labels = [
            policy.label("click", {"element_token": "snap:12"}),
            policy.label("double_click", {"element_token": "snap:12"}),
            policy.label("right_click", {"element_token": "snap:12"}),
            policy.label("set_value", {"element_token": "snap:12"}),
            policy.label("launch_app", {"name": long_label}),
            policy.label(
                "hotkey",
                {**AT, "keys": ["ctrl", "shift", "alt", "veryveryverylongkeyname"]},
            ),
        ]
        for label in labels:
            self.assertLess(len(label), 60)


class FullObservationTests(unittest.TestCase):
    def test_window_reads_never_offer_or_pass_delta_or_file_arguments(self):
        policy = TaskPolicy(background=False)
        raw = [
            {
                "name": "get_window_state",
                "description": "read",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "pid": {"type": "integer"},
                        "since": {"type": "string"},
                        "screenshot_out_file": {"type": "string"},
                        "tree_format": {"type": "string"},
                        "query": {"type": "string"},
                    },
                    "required": ["pid", "since"],
                },
            }
        ]
        parameters = policy.tool_defs(raw)[0]["function"]["parameters"]
        self.assertEqual(set(parameters["properties"]), {"pid"})
        self.assertEqual(parameters["required"], ["pid"])
        self.assertEqual(
            raw[0]["inputSchema"]["required"], ["pid", "since"]
        )
        self.assertEqual(
            set(raw[0]["inputSchema"]["properties"]),
            {"pid", "since", "screenshot_out_file", "tree_format", "query"},
        )
        decision = policy.check(
            "get_window_state",
            {
                "pid": 1,
                "window_id": 2,
                "since": "s1",
                "screenshot_out_file": "x.png",
                "tree_format": "elements",
                "query": "Send",
            },
        )
        self.assertEqual(decision.kind, "allow")
        self.assertEqual(decision.arguments, {"pid": 1, "window_id": 2})

    def test_click_schemas_gain_optional_target_text(self):
        policy = TaskPolicy(background=False)
        schema = {"type": "object", "properties": {"x": {"type": "number"}}}
        raw = [
            {"name": "click", "description": "c", "inputSchema": schema},
            {"name": "double_click", "description": "d", "inputSchema": schema},
            {"name": "right_click", "description": "r", "inputSchema": schema},
        ]
        defs = {
            item["function"]["name"]: item["function"]["parameters"]
            for item in policy.tool_defs(raw)
        }
        for name in ("click", "double_click"):
            with self.subTest(name=name):
                properties = defs[name]["properties"]
                self.assertIn("target_text", properties)
                self.assertEqual(properties["target_text"]["type"], "string")
                self.assertEqual(
                    properties["target_text"]["description"],
                    "Visible text of the element at x,y. Required when clicking by x,y.",
                )
                self.assertNotIn("target_text", defs[name].get("required", []))
        self.assertNotIn("target_text", defs["right_click"]["properties"])
        self.assertIs(defs["right_click"], schema)


# The shape of a real Chrome window: the frame, then each page below its Document.
USERS_TREE = (
    "window_id=500 pid=40 elements=16 snapshot_id=s7 ui_tree_revision=1\n"
    'element_token for row [N] = s7:N (row [1] is "s7:1")\n'
    "\n"
    '- Window "Inbox - Google Chrome"\n'
    '  - Pane "Google Chrome"\n'
    '      - [73] Button "Close" [actions=[invoke]]\n'
    '        - [70] Button "Back" [actions=[invoke]]\n'
    '        - [71] Button "Reload" [actions=[invoke]]\n'
    '          - [5] Edit "Address and search bar" [value="mail.example.com" actions=[set_value]]\n'
    '        - [10] Document "Inbox" [value="https://mail.example.com" actions=[set_value,scroll]]\n'
    '            - [50] Button "Send" [actions=[invoke]]\n'
    '            - Group "Compose"\n'
    '              - [51] Edit "Message body" [actions=[set_value]]\n'
    '              - [60] Edit "Email address" [actions=[set_value]]\n'
    '              - [61] Button "Close" [actions=[invoke]]\n'
    '            - [81] TabItem "Primary" [selected=false actions=[select]]\n'
    '            - [82] Hyperlink "Open in new tab" [actions=[invoke]]\n'
    '        - [32] Document [value="chrome://newtab-footer/" actions=[set_value,scroll]]\n'
    '          - [83] Button "Customize Chrome" [actions=[toggle]]\n'
    '                - [91] TabItem "Inbox" [selected=false actions=[select]]\n'
    '                  - [94] Button "Close" [actions=[invoke]]\n'
    '                - [92] TabItem "Draft" [selected=true actions=[select]]\n'
    '          - [93] Button "New tab" [actions=[invoke]]'
)
USERS = {"pid": 40, "window_id": 500}


class UsersBrowserWindowTests(unittest.TestCase):
    """A browser window open before the task is the user's: its tabs and address stay theirs."""

    def policy(self, background=False):
        policy = TaskPolicy(background, users_browsers=frozenset({500}))
        policy.observe(USERS_TREE)
        return policy

    def kinds(self, policy, calls):
        return [policy.check(name, args).kind for name, args in calls]

    def test_tabs_and_the_address_bar_are_refused(self):
        policy = self.policy()
        calls = [
            ("hotkey", {**USERS, "keys": ["ctrl", "t"]}),
            ("hotkey", {**USERS, "keys": "Ctrl+L"}),
            ("hotkey", {**USERS, "keys": ["ctrl", "w"]}),
            ("hotkey", {**USERS, "keys": ["ctrl", "tab"]}),
            ("hotkey", {**USERS, "keys": ["alt", "d"]}),
            ("press_key", {**USERS, "key": "t", "modifiers": ["ctrl"]}),
            ("press_key", {**USERS, "key": "F6"}),
            ("click", {"element_token": "s7:93"}),
            ("click", {"element_token": "s7:91"}),
            ("set_value", {"element_token": "s7:5", "value": "chatgpt.com"}),
            ("type_text", {"element_token": "s7:5", "text": "chatgpt.com"}),
            ("click", {**USERS, "x": 30, "y": 10, "target_text": "New tab"}),
            ("click", {**USERS, "x": 30, "y": 10, "target_text": "Chrome tab Inbox"}),
            ("double_click", {**USERS, "x": 200, "y": 10, "target_text": "empty tab strip"}),
            ("right_click", {**USERS, "x": 100, "y": 100, "target_text": "link"}),
            ("right_click", {"element_token": "s7:51"}),
            ("type_text", {**USERS, "text": "https://example.com"}),
            ("click", {"element_token": "s7:94"}),
            ("hotkey", {**USERS, "keys": ["ctrl", "shift", "w"]}),
            ("hotkey", {**USERS, "keys": ["alt", "f4"]}),
            ("hotkey", {**USERS, "keys": ["ctrl", "shift", "pagedown"]}),
            ("hotkey", {**USERS, "keys": ["ctrl", "u"]}),
            ("hotkey", {**USERS, "keys": ["alt", "left"]}),
            ("hotkey", {**USERS, "keys": ["ctrl", "r"]}),
            ("press_key", {**USERS, "key": "F5"}),
            ("hotkey", {**USERS, "keys": ["Ctrl+T"]}),
            ("press_key", {**USERS, "key": "Ctrl+T"}),
            ("press_key", {**USERS, "key": "t", "modifiers": "ctrl"}),
            ("click", {"element_token": "s7:70"}),
            ("click", {"element_token": "s7:71"}),
            ("click", {"element_token": "s7:73"}),
            ("click", {"element_token": "s7:094"}),
            ("click", {"element_token": "s7:83"}),
            ("set_value", {"element_token": "s7:10", "value": "https://example.com"}),
            ("set_value", {**USERS, "element_token": "ghost:5", "value": "https://example.com"}),
            ("hotkey", {"element_token": "ghost:99", "keys": ["ctrl", "t"]}),
            ("hotkey", {**USERS, "keys": ["ctrl", "shift", "o"]}),
            ("hotkey", {**USERS, "keys": ["ctrl", "shift", "a"]}),
            ("press_key", {**USERS, "key": "o", "modifiers": ["ctrl", "shift"]}),
        ]
        for (name, args), decision in zip(calls, [policy.check(n, a) for n, a in calls]):
            with self.subTest(name=name, args=args):
                self.assertEqual(decision.kind, "deny")
                self.assertIn(
                    decision.reason,
                    (USERS_BROWSER_REASON, USERS_BROWSER_TOKEN_REASON, UNSEEN_TOKEN_REASON),
                )

    def test_the_page_itself_still_works(self):
        policy = self.policy()
        self.assertEqual(
            self.kinds(
                policy,
                [
                    ("set_value", {"element_token": "s7:51", "value": "Hi"}),
                    ("hotkey", {**USERS, "keys": ["ctrl", "c"]}),
                    ("press_key", {**USERS, "key": "Enter"}),
                    ("set_value", {"element_token": "s7:60", "value": "a@b.c"}),
                    ("type_text", {"element_token": "s7:51", "text": "Hello"}),
                ],
            ),
            ["allow", "allow", "allow", "allow", "allow"],
        )
        self.assertNotEqual(policy.check("click", {"element_token": "s7:61"}).kind, "deny")
        self.assertNotEqual(policy.check("click", {"element_token": "s7:81"}).kind, "deny")
        self.assertNotEqual(policy.check("click", {"element_token": "s7:82"}).kind, "deny")
        self.assertEqual(policy.check("click", {"element_token": "s7:50"}).kind, "confirm")

    def test_a_window_released_by_the_user_is_free(self):
        policy = self.policy()
        policy.release(500)
        self.assertEqual(policy.check("hotkey", {**USERS, "keys": ["ctrl", "t"]}).kind, "allow")

    def test_the_tasks_own_browser_window_is_free(self):
        policy = TaskPolicy(False, users_browsers=frozenset({999}))
        policy.observe(USERS_TREE)
        self.assertEqual(
            self.kinds(
                policy,
                [
                    ("hotkey", {**USERS, "keys": ["ctrl", "t"]}),
                    ("set_value", {"element_token": "s7:5", "value": "chatgpt.com"}),
                    ("click", {"element_token": "s7:93"}),
                ],
            ),
            ["allow", "allow", "allow"],
        )


class GoalConstraintTests(unittest.TestCase):
    """Explicit negative goal constraints, unsolicited saves, and the action_window helper."""

    def test_forbid_save_denies_save_actions(self):
        policy = TaskPolicy(False, goal="Add a line to the note. Don't save anything.")
        policy.observe(
            'window_id=10 pid=100 snapshot_id=n1\n'
            '- Window "Note - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
            '  - [2] MenuItem "Save as" [actions=[invoke]]\n'
        )
        for name, args in (
            ("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}),
            ("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "shift", "s"]}),
            ("press_key", {"pid": 100, "window_id": 10, "key": "s", "modifiers": ["ctrl"]}),
            ("press_key", {"pid": 100, "window_id": 10, "key": "F12"}),
            ("click", {"element_token": "n1:1"}),
            ("click", {"element_token": "n1:2"}),
            ("click", {"pid": 100, "window_id": 10, "x": 5, "y": 5, "target_text": "Save"}),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "deny")

    def test_forbid_modify_denies_mutations_but_allows_navigation(self):
        policy = TaskPolicy(False, goal="Tell me what the note says, read only.")
        self.assertEqual(
            policy.check("get_window_state", {"pid": 100, "window_id": 10}).kind, "allow"
        )
        for name, args in (
            ("type_text", {"pid": 100, "window_id": 10, "text": "x"}),
            ("set_value", {"pid": 100, "window_id": 10, "value": "x"}),
            ("press_key", {"pid": 100, "window_id": 10, "key": "BackSpace"}),
            ("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "v"]}),
        ):
            with self.subTest(denied=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "deny")
        for name, args in (
            ("press_key", {"pid": 100, "window_id": 10, "key": "Down"}),
            ("press_key", {"pid": 100, "window_id": 10, "key": "Escape"}),
            ("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "c"]}),
        ):
            with self.subTest(allowed=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "allow")

    def test_forbid_launch_denies_launch_app(self):
        policy = TaskPolicy(False, goal="Copy the answer. Don't open any applications.")
        self.assertEqual(policy.check("launch_app", {"name": "Notepad"}).kind, "deny")

    def test_unsolicited_save_confirms_but_explicit_save_allows(self):
        edit_only = TaskPolicy(False, goal="Put the draft on the same note.")
        edit_only.observe(
            'window_id=10 pid=100 snapshot_id=n2\n'
            '- Window "Schedule - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
        )
        self.assertEqual(
            edit_only.check("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}).kind,
            "confirm",
        )
        self.assertEqual(edit_only.check("click", {"element_token": "n2:1"}).kind, "confirm")

        explicit = TaskPolicy(False, goal="Save the note as Tennis-split-19Dec.txt.")
        explicit.observe(
            'window_id=10 pid=100 snapshot_id=n3\n'
            '- Window "Split - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
        )
        self.assertEqual(
            explicit.check("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}).kind,
            "allow",
        )

    def test_empty_goal_does_not_confirm_save(self):
        policy = TaskPolicy(False, goal="")
        policy.observe(
            'window_id=10 pid=100 snapshot_id=n4\n'
            '- Window "Note - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
        )
        self.assertNotEqual(
            policy.check("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}).kind,
            "confirm",
        )

    def test_action_window_is_public(self):
        policy = TaskPolicy(False)
        policy.observe(
            'window_id=10 pid=100 snapshot_id=n5\n'
            '- Window "Note - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
        )
        self.assertEqual(policy.action_window({"window_id": 10}), 10)
        self.assertEqual(policy.action_window({"element_token": "n5:1"}), 10)
        self.assertIsNone(policy.action_window({}))
        self.assertIsNone(policy.action_window("not a dict"))


TASK_BROWSER_USER_TREE = (
    "window_id=500 pid=40 elements=16 snapshot_id=b1 ui_tree_revision=1\n"
    '- Window "Inbox - Google Chrome"\n'
    '  - Pane "Google Chrome"\n'
    '      - [73] Button "Close" [actions=[invoke]]\n'
    '        - [70] Button "Back" [actions=[invoke]]\n'
    '        - [71] Button "Reload" [actions=[invoke]]\n'
    '          - [5] Edit "Address and search bar" [value="mail.example.com" actions=[set_value]]\n'
    '        - [10] Document "Inbox" [value="https://mail.example.com" actions=[set_value,scroll]]\n'
    '            - [51] Edit "Search" [actions=[set_value]]\n'
    '                - [91] TabItem "Inbox" [selected=true actions=[select]]\n'
    '                - [92] TabItem "Draft" [selected=false actions=[select]]\n'
    '          - [93] Button "New tab" [actions=[invoke]]'
)

TASK_BROWSER_TASK_TREE = (
    "window_id=500 pid=40 elements=16 snapshot_id=b2 ui_tree_revision=2\n"
    '- Window "HEAD Speed Pro Search - Google Chrome"\n'
    '  - Pane "Google Chrome"\n'
    '      - [73] Button "Close" [actions=[invoke]]\n'
    '        - [70] Button "Back" [actions=[invoke]]\n'
    '        - [71] Button "Reload" [actions=[invoke]]\n'
    '          - [5] Edit "Address and search bar" [value="example.com/search" actions=[set_value]]\n'
    '        - [10] Document "HEAD Speed Pro Search" [value="https://example.com/search" actions=[set_value,scroll]]\n'
    '            - [51] Hyperlink "Used HEAD Speed Pro Listing 1" [actions=[invoke]]\n'
    '                - [91] TabItem "Inbox" [selected=false actions=[select]]\n'
    '                - [92] TabItem "Draft" [selected=false actions=[select]]\n'
    '                - [95] TabItem "HEAD Speed Pro Search" [selected=true actions=[select]]\n'
    '          - [93] Button "New tab" [actions=[invoke]]'
)

TASK_BROWSER_BACK_USER_TREE = (
    "window_id=500 pid=40 elements=16 snapshot_id=b3 ui_tree_revision=3\n"
    '- Window "Inbox - Google Chrome"\n'
    '  - Pane "Google Chrome"\n'
    '      - [73] Button "Close" [actions=[invoke]]\n'
    '        - [70] Button "Back" [actions=[invoke]]\n'
    '          - [5] Edit "Address and search bar" [value="mail.example.com" actions=[set_value]]\n'
    '        - [10] Document "Inbox" [value="https://mail.example.com" actions=[set_value,scroll]]\n'
    '                - [91] TabItem "Inbox" [selected=true actions=[select]]\n'
    '                - [92] TabItem "Draft" [selected=false actions=[select]]\n'
    '                - [95] TabItem "HEAD Speed Pro Search" [selected=false actions=[select]]\n'
    '          - [93] Button "New tab" [actions=[invoke]]'
)

TASK_BROWSER = {"pid": 40, "window_id": 500}


class TaskOwnedBrowserTabTests(unittest.TestCase):
    """A task tab opened in a user browser window may navigate, but the user's tabs stay theirs."""

    def policy(self, goal="Find rackets. Use one browser tab."):
        return TaskPolicy(
            False,
            goal=goal,
            browser=Browser("chrome", r"C:\Chrome\chrome.exe"),
            users_browsers=frozenset({500}),
        )

    def open_task_tab(self, policy, title="HEAD Speed Pro Search - Google Chrome"):
        policy.note_task_tab(500, title)
        policy.observe(TASK_BROWSER_TASK_TREE)

    def test_user_frame_is_protected_before_a_task_tab_opens(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        for name, args in (
            ("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "l"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["alt", "left"]}),
            ("set_value", {"element_token": "b1:5", "value": "https://x"}),
            ("click", {"element_token": "b1:70"}),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "deny")

    def test_task_owned_tab_allows_in_tab_navigation(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        self.open_task_tab(policy)
        for name, args in (
            ("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "l"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["alt", "d"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["alt", "left"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["alt", "right"]}),
            ("press_key", {**TASK_BROWSER, "key": "F5"}),
            ("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "r"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "shift", "r"]}),
            ("click", {"element_token": "b2:70"}),
            ("click", {"element_token": "b2:71"}),
            ("set_value", {"element_token": "b2:5", "value": "https://example.com/item/1"}),
            ("type_text", {"element_token": "b2:5", "text": "example.com"}),
        ):
            with self.subTest(allowed=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "allow")

    def test_task_owned_tab_still_protects_tab_strip_and_close(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        self.open_task_tab(policy)
        for name, args in (
            ("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "t"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "w"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "tab"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "shift", "tab"]}),
            ("hotkey", {**TASK_BROWSER, "keys": ["alt", "f4"]}),
            ("click", {"element_token": "b2:91"}),
            ("click", {"element_token": "b2:93"}),
            ("click", {"element_token": "b2:73"}),
        ):
            with self.subTest(denied=name, args=args):
                self.assertEqual(policy.check(name, args).kind, "deny")

    def test_user_tab_selected_again_is_protected(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        self.open_task_tab(policy)
        policy.observe(TASK_BROWSER_BACK_USER_TREE)
        self.assertEqual(
            policy.check("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "l"]}).kind, "deny"
        )
        self.assertEqual(
            policy.check("set_value", {"element_token": "b3:5", "value": "https://x"}).kind, "deny"
        )

    def test_url_launch_recorded_before_first_observation_fails_closed(self):
        policy = self.policy()
        policy.record("launch_app", {"urls": ["https://example.com/search"]})
        policy.observe(TASK_BROWSER_TASK_TREE)
        self.assertEqual(
            policy.check("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "l"]}).kind, "deny"
        )

    def test_url_launch_after_observation_marks_task_tab(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        policy.record("launch_app", {"urls": ["https://example.com/search"]})
        policy.observe(TASK_BROWSER_TASK_TREE)
        self.assertEqual(
            policy.check("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "l"]}).kind, "allow"
        )

    def test_url_launch_with_its_own_program_does_not_mark_user_window(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        policy.record(
            "launch_app",
            {"name": "Firefox", "path": r"C:\Firefox\firefox.exe", "additional_arguments": ["https://example.com"]},
        )
        policy.observe(TASK_BROWSER_TASK_TREE)
        self.assertEqual(
            policy.check("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "l"]}).kind, "deny"
        )

    def test_note_task_tab_ignores_invalid_input(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        policy.note_task_tab("not-an-int", "x")
        policy.note_task_tab(500, "")
        policy.note_task_tab(500, 123)
        self.assertEqual(
            policy.check("hotkey", {**TASK_BROWSER, "keys": ["ctrl", "l"]}).kind, "deny"
        )

    def test_single_browser_tab_denies_second_url_launch(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        first = policy.check("launch_app", {"urls": ["https://example.com/search"]})
        self.assertEqual(first.kind, "allow")
        policy.record("launch_app", first.arguments)
        policy.observe(TASK_BROWSER_TASK_TREE)
        second = policy.check("launch_app", {"urls": ["https://example.com/item/2"]})
        self.assertEqual(second.kind, "deny")

    def test_single_browser_tab_denies_url_in_additional_arguments(self):
        policy = self.policy()
        policy.observe(TASK_BROWSER_USER_TREE)
        policy.note_task_tab(500, "HEAD Speed Pro Search - Google Chrome")
        policy.observe(TASK_BROWSER_TASK_TREE)
        second = policy.check(
            "launch_app", {"additional_arguments": ["https://example.com/item/2"]}
        )
        self.assertEqual(second.kind, "deny")

    def test_second_launch_allowed_without_single_tab_goal(self):
        policy = self.policy(goal="Find rackets.")
        policy.observe(TASK_BROWSER_USER_TREE)
        policy.record("launch_app", {"urls": ["https://example.com/a"]})
        self.assertEqual(
            policy.check("launch_app", {"urls": ["https://example.com/b"]}).kind, "allow"
        )


class GoalParsingEdgeTests(unittest.TestCase):
    """Negative and mid-sentence phrasing in the goal is parsed the way the rules require."""

    def test_dont_open_browser_is_a_launch_ban(self):
        policy = TaskPolicy(False, goal="Don't open Chrome.")
        self.assertEqual(policy.check("launch_app", {"name": "Notepad"}).kind, "deny")

    def test_dont_open_in_browser_is_only_a_browser_choice(self):
        policy = TaskPolicy(
            False, "Don't open this in Edge", Browser("chrome", "chrome.exe"), [Browser("edge", "msedge.exe")]
        )
        opened = policy.check("launch_app", {"urls": ["https://a.example"]})
        self.assertEqual(opened.kind, "allow")
        self.assertEqual(opened.arguments["path"], "chrome.exe")

    def test_negated_save_does_not_count_as_explicit_save(self):
        policy = TaskPolicy(False, goal="Put the draft on the note. Don't export it.")
        policy.observe(
            'window_id=10 pid=100 snapshot_id=e1\n'
            '- Window "Note - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
        )
        self.assertEqual(
            policy.check("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}).kind,
            "confirm",
        )

    def test_mid_goal_filename_counts_as_explicit_save(self):
        policy = TaskPolicy(False, goal="Put it in notes.txt now.")
        policy.observe(
            'window_id=10 pid=100 snapshot_id=e2\n'
            '- Window "Note - Notepad"\n'
            '  - [1] MenuItem "Save" [actions=[invoke]]\n'
        )
        self.assertEqual(
            policy.check("hotkey", {"pid": 100, "window_id": 10, "keys": ["ctrl", "s"]}).kind,
            "allow",
        )

    def test_read_only_allows_other_read_shortcuts(self):
        policy = TaskPolicy(False, goal="Tell me what the note says, read only.")
        for keys in (["ctrl", "c"], ["ctrl", "a"], ["ctrl", "insert"]):
            with self.subTest(keys=keys):
                self.assertEqual(
                    policy.check("hotkey", {"pid": 100, "window_id": 10, "keys": keys}).kind,
                    "allow",
                )
        self.assertEqual(
            policy.check("hotkey", {"pid": 100, "window_id": 10, "keys": ["shift", "insert"]}).kind,
            "deny",
        )


if __name__ == "__main__":
    unittest.main()