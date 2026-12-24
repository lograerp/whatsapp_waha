# Part of Odoo. See LICENSE file for full copyright and licensing details.
from psycopg2 import IntegrityError

from odoo.tools import mute_logger

from .common import WahaTestCommon


class TestUnique(WahaTestCommon):
    """Rules kept by the database."""

    def assertRejected(self, function):
        with mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            function()
            self.env.flush_all()

    def _message(self, uid, account=None):
        return self.env['waha.message'].create({
            'wa_account_id': (account or self.account).id, 'msg_uid': uid,
            'message_type': 'inbound', 'state': 'received', 'body': 'x',
        })

    def _account(self, session):
        return self.env['waha.account'].create({
            'name': session, 'waha_url': 'http://localhost:3000', 'session_name': session,
            'notify_user_ids': [(4, self.admin_user.id)],
        })

    def test_message_id(self):
        self._message('uid_1')
        self.assertRejected(lambda: self._message('uid_1'))
        self._message('uid_1', self._account('other'))
        self._message(False)
        self._message(False)

    def test_one_channel_per_chat(self):
        self.make_waha_channel(chat_id='1203@g.us')
        self.assertRejected(lambda: self.make_waha_channel(chat_id='1203@g.us'))
        self.make_waha_channel(chat_id='1203@g.us', account=self._account('other'))

    def test_old_duplicates_archived_do_not_block(self):
        old = self.make_waha_channel(chat_id='1204@g.us')
        old.write({'active': False, 'is_whatsapp': False})
        self.env.flush_all()
        self.make_waha_channel(chat_id='1204@g.us')

    def test_archived_channel_is_reused(self):
        channel = self.make_waha_channel(chat_id='1205@g.us')
        channel.active = False
        found = self.env['discuss.channel'].find_or_create_wa(self.account, '1205@g.us')
        self.assertEqual(found, channel)
        self.assertTrue(channel.active)

    def test_session_and_contact(self):
        self._account('repeated')
        self.assertRejected(lambda: self._account('repeated'))
        self.make_waha_partner()
        self.assertRejected(self.make_waha_partner)
