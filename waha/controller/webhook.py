# -*- coding: utf-8 -*-
import hmac
import json
import logging
import random
import time
from contextlib import closing
from datetime import datetime, timedelta

from psycopg2 import IntegrityError, InternalError, OperationalError

from odoo import http, fields
from odoo.exceptions import ConcurrencyError
from odoo.http import request
from odoo.sql_db import db_connect

from ..models.waha_account import WAHA_MESSAGE_LOCK, WAHA_SEND_LOCK

_logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5


class WahaWebhookController(http.Controller):
    
    @http.route('/waha/webhook', type='http', auth='public', methods=['POST'], csrf=False)
    def waha_webhook(self, **kwargs):
        """
        Webhook endpoint for WAHA events
        
        WAHA sends webhooks for:
        - message: message received
        - message.any: any message, also those sent from Odoo or from the phone
        - message.ack: delivery progress of a sent message (sent, delivered, read)
        - session.status: Session status change
        """
        # Errors are NOT turned into a 200 answer: Odoo rolls back and answers
        # 500, so the event is not reported as processed and WAHA can resend it.
        # Serialization failures are retried by Odoo itself.
        try:
            data = json.loads(request.httprequest.data.decode('utf-8'))
        except ValueError:
            return self._json_response({'status': 'error', 'message': 'Invalid JSON'}, status=400)
        if not isinstance(data, dict):
            return self._json_response({'status': 'error', 'message': 'Invalid payload'}, status=400)

        session_name = data.get('session')
        account = request.env['waha.account'].sudo().search([
            ('session_name', '=', session_name)
        ], limit=1)
        if not account:
            _logger.warning('No account found for session: %s', session_name)
            return self._json_response({'status': 'error', 'message': 'Session not found'})

        # Verify token when configured.
        # Priority: URL query param ?token= first, then X-Webhook-Token header.
        if account.webhook_verify_token:
            received = (
                request.httprequest.args.get('token')
                or request.httprequest.headers.get('X-Webhook-Token', '')
            ).strip()
            if not hmac.compare_digest(
                received.encode(), account.webhook_verify_token.strip().encode()
            ):
                _logger.warning('Webhook token mismatch for session %s', session_name)
                return self._json_response({'status': 'error', 'message': 'Invalid token'}, status=403)

        event = data.get('event')
        payload = data.get('payload') or {}
        _logger.info(
            'WAHA webhook: event=%s session=%s id=%s',
            event, session_name, payload.get('id') if isinstance(payload, dict) else None,
        )

        if event in ('message', 'message.any'):
            self._process_message_event(account, data)
        elif event == 'message.ack':
            self._handle_message_ack(data)
        elif event == 'session.status':
            self._handle_session_status(data)
        else:
            _logger.info('Unhandled event type: %s', event)

        return self._json_response({'status': 'ok'})

    def _json_response(self, values, status=200):
        return request.make_response(
            json.dumps(values),
            headers=[('Content-Type', 'application/json')],
            status=status,
        )

    def _process_message_event(self, account, data):
        """Handle a message event so that it cannot be recorded twice.

        Odoo runs in REPEATABLE READ: a transaction never sees what others
        commit after its first query, so searching again in the same
        transaction is useless. Instead we wait on advisory locks taken in a
        separate connection, and only then start a new transaction:

        1. echo of a message sent through the API: wait for the sends in
           progress on the account to commit (they hold the lock shared);
        2. hold a lock per message id, because WAHA may deliver the same
           message twice at once (``message`` and ``message.any``).

        Different messages of the same chat are not serialized. If they collide,
        the database rejects one and it is processed again from the start.
        """
        payload = data.get('payload') or {}
        account_id = account.id
        with closing(db_connect(request.env.cr.dbname).cursor()) as lock_cr:
            if payload.get('fromMe') and payload.get('source') != 'app':
                self._wait_lock(lock_cr, WAHA_SEND_LOCK, str(account_id))
                lock_cr.rollback()  # only a barrier: do not block new sends
            self._wait_lock(lock_cr, WAHA_MESSAGE_LOCK, '%s:%s' % (account_id, payload.get('id')))
            for attempt in range(MAX_ATTEMPTS):
                request.env.cr.rollback()
                request.env.transaction.reset()
                try:
                    self._handle_incoming_message(data)
                    # Commit before the lock is released.
                    request.env.cr.commit()
                    return
                except (IntegrityError, OperationalError, InternalError, ConcurrencyError) as e:
                    # Another message created the same channel or contact, or
                    # updated the same channel: start again and use it.
                    if attempt == MAX_ATTEMPTS - 1:
                        raise
                    _logger.info('Message %s: retrying after %s', payload.get('id'), type(e).__name__)
                    time.sleep(random.uniform(0.05, 0.2 * (attempt + 1)))

    def _wait_lock(self, cr, namespace, key):
        cr.execute("SET LOCAL lock_timeout = '8s'")
        cr.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (namespace, key))

    def _handle_incoming_message(self, data):
        """
        Record a message reported by WAHA, received or sent (fromMe).
        
        Creates the waha.message and, if missing, its contact and Discuss
        channel. Nothing is created for the echo of a message sent by Odoo.
        Call it through _process_message_event, which takes the locks.
        """
        payload = data.get('payload', {})
        session_name = data.get('session')
        msg_uid = payload.get('id')
        if not msg_uid:
            _logger.warning('Message webhook without id: ignored')
            return
        
        _logger.info('=== Processing incoming message: %s ===', msg_uid)
        
        # Find account
        account = request.env['waha.account'].sudo().search([
            ('session_name', '=', session_name)
        ], limit=1)
        
        if not account:
            _logger.warning('No account found for session: %s', session_name)
            return
        
        # Check if message already exists by msg_uid
        existing = request.env['waha.message'].sudo().search([
            ('msg_uid', '=', msg_uid),
            ('wa_account_id', '=', account.id)
        ], limit=1)

        if existing:
            _logger.info('Message already exists: %s', existing.id)
            return

        # Check if this uid belongs to a multi-attachment batch sent by Odoo.
        # When N images are sent in one Discuss message, Odoo issues N WAHA API
        # calls and stores all resulting uids in attachment_msg_uids. Only the
        # first uid is written to msg_uid, so webhooks for uids 2..N would
        # otherwise create duplicate waha.message records.
        request.env.cr.execute(
            """SELECT id FROM waha_message
               WHERE wa_account_id = %s
               AND attachment_msg_uids::jsonb @> %s::jsonb
               LIMIT 1""",
            (account.id, json.dumps([msg_uid])),
        )
        if request.env.cr.fetchone():
            _logger.info(
                'msg_uid %s is a secondary attachment uid — skipping duplicate creation',
                msg_uid,
            )
            return

        # Extract message context
        context = self._extract_message_context(payload)

        # Echo of a message sent by Odoo whose id was never stored (WAHA
        # timed out or answered without id): complete that record instead
        # of creating another one. Only recent ones, so that a new "ok" is
        # not attached to an old failed "ok".
        if context['from_me'] and payload.get('source') != 'app' and context['body'] and context['chat_id']:
            twin = request.env['waha.message'].sudo().search([
                ('wa_account_id', '=', account.id),
                ('raw_chat_id', '=', context['chat_id']),
                ('message_type', '=', 'outbound'),
                ('body', '=', context['body']),
                ('msg_uid', 'in', [False, '']),
                ('state', 'in', ['outgoing', 'sent', 'error']),
                ('sent_from_device', '=', False),
                ('create_date', '>=', fields.Datetime.now() - timedelta(minutes=10)),
            ], order='id desc', limit=1)
            if twin:
                _logger.info('Echo %s completes waha.message %s', msg_uid, twin.id)
                twin.write({
                    'msg_uid': msg_uid,
                    'state': 'sent',
                    'sent_date': twin.sent_date or context['wa_timestamp'],
                    'failure_type': False,
                    'failure_reason': False,
                })
                return

        # Validate payload for raw_payload
        if not payload or not isinstance(payload, dict):
            _logger.error('Invalid payload for message %s: type=%s, value=%s', 
                        context['msg_uid'], type(payload).__name__, payload)
            valid_payload = {}
        else:
            valid_payload = payload
        
        # Resolve/create the WhatsApp channel BEFORE message creation.
        # discuss.channel is the single source of truth for conversations;
        # waha.message._compute_discuss_channel_id is a pure lookup and
        # never creates channels, so this explicit factory is the entry point.
        channel = None
        partner = None
        if context['chat_id']:
            if context['is_group']:
                channel = request.env['discuss.channel'].sudo().find_or_create_wa(
                    wa_account=account,
                    chat_id=context['chat_id'],
                )
            else:
                waha_partner = request.env['waha.partner'].sudo().find_or_create_by_lid_or_phone(
                    lid=context['sender_lid'],
                    phone=context['sender_phone'],
                    wa_account=account,
                    auto_enrich=True,
                )
                partner = waha_partner.partner_id if waha_partner else False
                channel = request.env['discuss.channel'].sudo().find_or_create_wa(
                    wa_account=account,
                    chat_id=context['chat_id'],
                    partner=partner,
                )
            _logger.info(
                'Resolved WhatsApp channel %s for chat_id %s (group=%s)',
                channel.id if channel else None, context['chat_id'], context['is_group'],
            )
        
        # Create waha.message with raw fields (relationships auto-computed)
        vals = {
            'msg_uid': context['msg_uid'],
            'wa_account_id': account.id,
            'discuss_channel_id': channel.id if channel else False,
            'message_type': 'outbound' if context['from_me'] else 'inbound',
            'state': 'sent' if context['from_me'] else 'received',
            'body': context['body'],
            'raw_chat_id': context['chat_id'],
            'raw_sender_lid': context['sender_lid'],
            'raw_sender_phone': context['sender_phone'],
            'wa_timestamp': context['wa_timestamp'],
            'raw_payload': valid_payload,
        }

        # Everything not sent through the API counts as sent from the phone.
        # Stored for visibility only: it must never be re-sent.
        if context['from_me']:
            vals['sent_from_device'] = (payload.get('source', '') != 'api')
        
        if context['participant']:
            vals['participant_id'] = context['participant']
        
        # Handle reply_to from quoted message
        if context.get('reply_to_stanza_id'):
            stanza_id = context['reply_to_stanza_id']
            original_msg = self._find_reply_to_message(
                request.env,
                account,
                context['chat_id'],
                stanza_id,
            )
            
            if original_msg:
                vals['reply_to_message_id'] = original_msg.id
                vals['reply_to_msg_uid'] = original_msg.msg_uid
                _logger.info('Message is reply to stanzaID %s (found msg: %s)', stanza_id, original_msg.id)
            else:
                _logger.warning('Reply to message with ID %s not found', stanza_id)
        
        message_env = request.env['waha.message'].sudo()
        if context['from_me']:
            message_env = message_env.with_context(
                allow_outbound_discuss_sync=True,
                waha_webhook_source=payload.get('source', ''),
            )
        message = message_env.create(vals)
        _logger.info('Created waha.message: %s (type=%s, relations auto-computed)',
                    message.id, context['from_me'] and 'outbound' or 'inbound')
        
        # Get auto-computed channel and partner
        channel = message.discuss_channel_id
        partner = message.partner_id
        
        _logger.info('Resolved relations: channel=%s, partner=%s, mail_message=%s', 
                    channel.id if channel else None,
                    partner.id if partner else None,
                    message.mail_message_id.id if message.mail_message_id else None)
        
        if not channel:
            _logger.error('Failed to resolve channel for message %s', message.id)
            return
        
        # Log discuss channel details
        _logger.info('Discuss channel details: id=%s, name=%s, type=%s, members=%s',
                   channel.id,
                   channel.name,
                   channel.channel_type,
                   len(channel.channel_partner_ids))
        
        # In both directions create() already posted the message in Discuss
        # (_compute_mail_message_id). From here on it is only logged.
        if not context['from_me']:
            if not partner:
                _logger.warning('No partner for inbound message %s', message.id)
            
            discuss_channel = channel
            if discuss_channel and message.mail_message_id:
                _logger.info('Discuss message auto-created: %s', message.mail_message_id.id)
            else:
                _logger.warning('Failed to auto-create discuss message for %s', message.id)
        else:
            _logger.info('Skipping discuss.message for outbound message (already exists)')
        
        # Download the media, if any (needs the Discuss message to exist)
        message.process_payload_media()
        
        # Update channel activity
        channel._touch_wa_activity(message.wa_timestamp)
        
        _logger.info('Successfully processed incoming message: %s', message.id)

    def _extract_message_context(self, payload):
        """
        Extract and normalize message context from WAHA payload
        
        Returns:
            dict with parsed message information
        """
        # Extract basic info
        from_raw = payload.get('from', '')
        to_raw = payload.get('to', '')
        from_me = payload.get('fromMe', False)
        participant = payload.get('participant', '')

        _logger.info('Extracting context: from=%s, to=%s, fromMe=%s, participant=%s', from_raw, to_raw, from_me, participant)

        # For outbound (fromMe=True) the chat is identified by the recipient.
        # For inbound, the chat is identified by the sender.
        chat_id = to_raw if from_me else from_raw
        is_group = '@g.us' in chat_id

        # sender_raw represents the contact (the other party), used to resolve waha.partner.
        # For outbound: contact is the recipient (to_raw for 1-1, participant for groups).
        # For inbound: contact is the sender (from_raw for 1-1, participant for groups).
        if from_me:
            sender_raw = participant if (is_group and participant) else to_raw
        else:
            sender_raw = participant if (is_group and participant) else from_raw

        _logger.info('Sender raw: %s (is_group=%s)', sender_raw, is_group)
        
        # Determine if it's a LID or phone number
        sender_lid = None
        sender_phone = None
        
        if '@lid' in sender_raw:
            # It's a LID
            sender_lid = sender_raw.split('@')[0]
            _logger.info('Extracted LID: %s', sender_lid)
        elif '@c.us' in sender_raw:
            # It's a phone number
            sender_phone = sender_raw.split('@')[0]
            _logger.info('Extracted phone: %s', sender_phone)
        else:
            # Fallback - treat as phone
            sender_phone = sender_raw.split('@')[0] if '@' in sender_raw else sender_raw
            _logger.info('Fallback phone: %s', sender_phone)
        
        # Extract content
        body = payload.get('body', '')
        if isinstance(body, dict):
            body = body.get('text', '') or str(body)
        elif not isinstance(body, str):
            body = str(body) if body else ''

        # Resolve @mentions to contact names
        mentioned_ids = payload.get('mentionedIds', [])
        if mentioned_ids and body:
            body = self._resolve_mentions(body, mentioned_ids)
        
        # Extract timestamp
        timestamp_value = payload.get('timestamp')
        wa_timestamp = None
        if timestamp_value is not None:
            try:
                wa_timestamp = datetime.fromtimestamp(int(timestamp_value))
            except (ValueError, TypeError):
                wa_timestamp = fields.Datetime.now()
        
        # Extract reply_to (quoted message)
        reply_to_stanza_id = None

        # Modern WAHA payloads expose quoted messages in top-level `replyTo`.
        # Older/engine-specific payloads may only expose `_data.quotedStanzaID`.
        # Prefer the full message id when it is available because it matches
        # our stored msg_uid exactly; fall back to stanza id suffix otherwise.
        reply_to = payload.get('replyTo') or {}
        if isinstance(reply_to, dict):
            reply_to_stanza_id = reply_to.get('id')

        _data = payload.get('_data', {})
        quoted_stanza_id = _data.get('quotedStanzaID')
        
        if not reply_to_stanza_id and quoted_stanza_id:
            reply_to_stanza_id = quoted_stanza_id
        if reply_to_stanza_id:
            _logger.info('Detected reply to message ID: %s', reply_to_stanza_id)
        
        return {
            'msg_uid': payload.get('id'),
            'from_me': from_me,
            'chat_id': chat_id,
            'is_group': is_group,
            'sender_lid': sender_lid,
            'sender_phone': sender_phone,
            'participant': participant,
            'body': body,
            'wa_timestamp': wa_timestamp or fields.Datetime.now(),
            'reply_to_stanza_id': reply_to_stanza_id,
        }

    def _resolve_mentions(self, body, mentioned_ids):
        """Replace raw WhatsApp mention IDs with contact names.

        WAHA sends mentions as e.g. ["11932090237110@lid", "5491234567890@c.us"].
        The body contains them as @11932090237110 (just the numeric part, no suffix).
        We look each one up in waha.partner and substitute the display name.
        """
        WahaPartner = request.env['waha.partner'].sudo()
        for raw_id in mentioned_ids:
            if not raw_id:
                continue

            numeric = raw_id.split('@')[0]
            suffix = raw_id.split('@')[1] if '@' in raw_id else ''

            partner = None
            # Try LID lookup for @lid entries AND for bare numeric IDs (no suffix).
            # WAHA sometimes omits the @lid suffix in mentionedIds.
            if suffix in ('lid', ''):
                partner = WahaPartner.search([('lid', '=', numeric)], limit=1)
            if not partner:
                partner = WahaPartner.search([('phone_number', '=', numeric)], limit=1)

            if partner and partner.display_name:
                body = body.replace(f'@{numeric}', f'@{partner.display_name}')

        return body

    def _find_reply_to_message(self, env, account, chat_id, reply_to_id):
        """Find the waha.message referenced by a WAHA reply payload."""
        if not reply_to_id:
            return env['waha.message']

        Message = env['waha.message'].sudo()
        base_domain = [
            ('wa_account_id', '=', account.id),
            ('raw_chat_id', '=', chat_id),
        ]

        # First try the exact modern WAHA replyTo.id value.
        message = Message.search(base_domain + [('msg_uid', '=', reply_to_id)], limit=1)
        if message:
            return message

        # Fallback for older `_data.quotedStanzaID`, which is often only the
        # suffix of the serialized WhatsApp message id.
        return Message.search(base_domain + [('msg_uid', 'ilike', reply_to_id)], limit=1)
    
    def _handle_message_ack(self, data):
        """
        Handle message acknowledgment webhook
        
        ACK values:
        - -1: ERROR
        - 0: PENDING
        - 1: SERVER
        - 2: DEVICE
        - 3: READ
        - 4: PLAYED
        """
        payload = data.get('payload', {})
        msg_uid = payload.get('id')
        
        if not msg_uid:
            _logger.warning('No message ID in ACK webhook')
            return
        
        # Find message by msg_uid
        messages = request.env['waha.message'].sudo().search([
            ('msg_uid', '=', msg_uid),
            ('wa_account_id.session_name', '=', data.get('session')),
        ])
        
        if not messages:
            _logger.warning('Message not found for ACK: %s', msg_uid)
            return
        
        # Delegate to waha.message.update_status_from_webhook
        # Old duplicates (before 19.0.2.2) share the id: keep all in step.
        for message in messages:
            message.update_status_from_webhook(payload)

    def _handle_session_status(self, data):
        """
        Handle session status change webhook
        
        Status values:
        - STOPPED
        - STARTING
        - SCAN_QR_CODE
        - WORKING
        - FAILED
        """
        session_name = data.get('session')
        payload = data.get('payload', {})
        status = payload.get('status')
        
        # Find account
        account = request.env['waha.account'].sudo().search([
            ('session_name', '=', session_name)
        ], limit=1)
        
        if not account:
            _logger.warning('No account found for session: %s', session_name)
            return
        
        # Map WAHA status to account status
        status_mapping = {
            'STOPPED': 'disconnected',
            'STARTING': 'connecting',
            'SCAN_QR_CODE': 'connecting',
            'WORKING': 'connected',
            'FAILED': 'error',
        }
        
        new_status = status_mapping.get(status)
        if new_status and new_status != account.status:
            account.write({'status': new_status})
            _logger.info('Account %s status updated to: %s', account.name, new_status)
