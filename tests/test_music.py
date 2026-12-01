import unittest

import music


class MusicHandlerTests(unittest.TestCase):
    def test_voice_and_chat_audio_commands_are_registered(self):
        commands = {
            command
            for handler in music.music_handlers()
            for command in handler.commands
        }
        self.assertTrue({"play", "audio", "pause", "resume", "skip", "stop", "queue", "song", "volume"}.issubset(commands))

    def test_chat_audio_handler_is_available_without_voice_session(self):
        self.assertTrue(callable(music.audio_command))
        # Chat audio uses the bot API and does not depend on the user-session
        # credentials required by the separate voice-chat assistant.
        self.assertFalse(music.music_ready() or not callable(music.audio_command))


if __name__ == "__main__":
    unittest.main()
