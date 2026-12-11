"""Native AppKit window placed where macOS centres the Accessibility Access alert (#126).

A text field, an "Apply change" button and a status label sit at the screen centre, where
universalAccessAuthWarn shows its alert. Each press records the field's text in DIR/state.json, so the
journey is checked independently of the session's own answers.

Usage: python fixtures/macos_tcc_alert.py DIR
"""

import json
from pathlib import Path
import sys

import AppKit
import objc
from Foundation import NSObject

WIDTH, HEIGHT = 480, 260


class Controller(NSObject):
    def initWithDirectory_(self, directory):
        self = objc.super(Controller, self).init()
        if self is None:
            return None
        self.directory = directory
        self.applied = []
        return self

    def apply_(self, _sender):
        editor = self.field.currentEditor()  # text still in the field editor counts too
        text = str(editor.string() if editor is not None else self.field.stringValue())
        self.applied.append(text)
        self.label.setStringValue_("AFTER · " + text)
        pending = self.directory / "state.tmp"
        pending.write_text(json.dumps({"applied": self.applied}, ensure_ascii=False), encoding="utf-8")
        pending.replace(self.directory / "state.json")


def edit_menu(app):
    """Standard Edit menu: without it the session's Cmd+A / Cmd+V never reach the field."""
    bar = AppKit.NSMenu.alloc().init()
    for title, items in (("App", (("Quit", "terminate:", "q"),)),
                         ("Edit", (("Cut", "cut:", "x"), ("Copy", "copy:", "c"), ("Paste", "paste:", "v"),
                                   ("Select All", "selectAll:", "a")))):
        holder = AppKit.NSMenuItem.alloc().init()
        menu = AppKit.NSMenu.alloc().initWithTitle_(title)
        for name, action, key in items:
            menu.addItemWithTitle_action_keyEquivalent_(name, action, key)
        holder.setSubmenu_(menu)
        bar.addItem_(holder)
    app.setMainMenu_(bar)


def main(directory):
    directory.mkdir(parents=True, exist_ok=True)
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
    edit_menu(app)
    screen = AppKit.NSScreen.mainScreen().frame()
    frame = AppKit.NSMakeRect((screen.size.width - WIDTH) / 2, screen.size.height - 120 - HEIGHT, WIDTH, HEIGHT)
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        frame, AppKit.NSWindowStyleMaskTitled, AppKit.NSBackingStoreBuffered, False)
    window.setTitle_("TCC alert fixture")
    content = window.contentView()
    controller = Controller.alloc().initWithDirectory_(directory)

    label = AppKit.NSTextField.labelWithString_("BEFORE")
    label.setFrame_(AppKit.NSMakeRect(40, 200, WIDTH - 80, 28))
    label.setAlignment_(AppKit.NSTextAlignmentCenter)
    label.setAccessibilityIdentifier_("status")
    field = AppKit.NSTextField.alloc().initWithFrame_(AppKit.NSMakeRect((WIDTH - 300) / 2, 140, 300, 28))
    field.setPlaceholderString_("Name")
    field.setAccessibilityIdentifier_("name-field")
    button = AppKit.NSButton.buttonWithTitle_target_action_("Apply change", controller, "apply:")
    button.setFrame_(AppKit.NSMakeRect((WIDTH - 160) / 2, 80, 160, 32))
    button.setAccessibilityIdentifier_("apply-button")
    for view in (label, field, button):
        content.addSubview_(view)
    controller.field, controller.label = field, label

    window.makeKeyAndOrderFront_(None)
    window.makeFirstResponder_(field)
    app.activateIgnoringOtherApps_(True)
    (directory / "ready").write_text(json.dumps({"frame": [frame.origin.x, frame.origin.y, WIDTH, HEIGHT]}))
    app.run()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
