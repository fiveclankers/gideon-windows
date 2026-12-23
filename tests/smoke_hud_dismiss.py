"""Opt-in native Windows smoke test. Run in a separate process on a desktop."""
import ctypes
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hud_win as hud


def main():
    commands = []
    render = hud._render_expanded_answer_impl
    present = hud._DibLayeredBase.render_image_to_hwnd
    close_point = None
    clicked = False
    post = ctypes.windll.user32.PostMessageW
    post.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]

    def track(*args, **kwargs):
        nonlocal close_point
        image, buttons, scroll = render(*args, **kwargs)
        if kwargs["expand_t"] >= 0.99 and "dismiss" in buttons:
            x, y, right, bottom = buttons["dismiss"]
            close_point = int((x + right) / 2) | (int((y + bottom) / 2) << 16)
        return image, buttons, scroll

    def click(renderer, hwnd, *args, **kwargs):
        nonlocal clicked
        result = present(renderer, hwnd, *args, **kwargs)
        if close_point and not clicked:
            clicked = True
            post(hwnd, 0x201, 1, close_point)
            post(hwnd, 0x202, 0, close_point)
            threading.Timer(0.55, post, args=(hwnd, 0x10, 0, 0)).start()
        return result

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "answer.json"
        controller = hud.HudStateController(answer_state_path=path)
        hud.answer_view_win.write_answer_state({"short_answer": "Testing HUD dismissal"}, path=path)
        controller.poll_answer_file()
        assert controller.answer_open
        with patch.object(hud, "HudStateController", return_value=controller), \
             patch.object(hud, "_send_daemon_cmd_bg", commands.append), \
             patch.object(hud, "_render_expanded_answer_impl", track), \
             patch.object(hud._DibLayeredBase, "render_image_to_hwnd", click):
            hud.run_hud_loop(state_file=Path(tmp) / "state.json", pipe_name=None)
        assert commands == [{"cmd": "answer_dismiss"}], commands
        assert not controller.answer_open
        print("Native HUD dismissed once and stayed closed")


if __name__ == "__main__":
    main()
