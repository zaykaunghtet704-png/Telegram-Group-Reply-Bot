import inspect
import unittest

from telegram.ext import CommandHandler

import music


class MusicHandlerTests(unittest.TestCase):
    def test_voice_and_chat_audio_commands_are_registered(self):
        commands = {
            command
            for handler in music.music_handlers()
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }
        self.assertTrue(
            {"play", "audio", "pause", "resume", "skip", "stop", "queue", "song", "volume"}
            .issubset(commands)
        )

    def test_chat_audio_handler_is_available_without_voice_session(self):
        self.assertTrue(callable(music.audio_command))
        # Chat audio uses the bot API and does not require voice-session credentials.
        self.assertNotIn("music_ready", inspect.getsource(music.audio_command))


if __name__ == "__main__":
    unittest.main()
