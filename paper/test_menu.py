import unittest
from unittest.mock import Mock
import stats_bot as bot


class Menu(unittest.TestCase):
    def test_owner_only_and_no_messages(self):
        api=Mock(side_effect=[True,True,[dict(command=k,description=v) for k,v in bot.MENU]])
        bot.configure_menu(api,7)
        self.assertEqual([x.args[0] for x in api.call_args_list],
                         ["setMyCommands","setChatMenuButton","getMyCommands"])
        self.assertEqual(api.call_args_list[0].kwargs['scope'],dict(type='chat',chat_id=7))
        self.assertEqual(api.call_args_list[1].kwargs['chat_id'],7)

    def test_removal_and_all_commands(self):
        reply=bot.response('/menu')
        self.assertEqual(reply['reply_markup'],dict(remove_keyboard=True))
        for command in ['/menu']+['/'+k for k,_ in bot.MENU]:
            data={'message':{'chat':{'type':'private','id':7},'from':{'id':7},'text':command}}
            self.assertTrue(bot.requested(data,7),command)
            self.assertFalse(bot.requested(data,8))
            if command!='/menu':
                self.assertIn(command,reply['text'])
