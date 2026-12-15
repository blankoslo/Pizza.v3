#!/usr/bin/env python
# -*- coding: utf-8 -*-
import pytz
import os
from injector import inject
from slack_sdk.errors import SlackApiError

from src.api.slack_api import SlackApi
from datetime import datetime, timedelta
from src.rsvp import RSVP
from src.broker.broker_client import BrokerClient
from src.injector import injector
import logging
from src.i18n import Translator

frontend_uri = os.environ["FRONTEND_URI"] if "FRONTEND_URI" in os.environ else None

class BotApi:
    @inject
    def __init__(self, logger: logging.Logger):
        self.REPLY_DEADLINE_IN_HOURS = int(os.environ["REPLY_DEADLINE_IN_HOURS"])
        self.REPLY_DEADLINE_DAY_BEFORE_IN_HOURS = 12
        self.REPLY_DEADLINE_SOON_IN_HOURS = 4
        self.HOURS_UNTIL_EVENT_IS_SOON = 12
        self.HOURS_BETWEEN_REMINDERS = int(os.environ["HOURS_BETWEEN_REMINDERS"])
        self.MINUTES_BEFORE_INVITATION_IS_MISSING = 15
        self.logger: logging.Logger = logger
        self.translator: Translator = injector.get(Translator)

    def _to_local_time(self, timestamp):
        # Naive timestamps from the database are in UTC
        if timestamp.tzinfo is None:
            timestamp = pytz.utc.localize(timestamp)
        return timestamp.astimezone(self.translator.timezone)

    def get_reply_deadline_in_hours(self, invited_at, event_time):
        if event_time is None:
            return self.REPLY_DEADLINE_IN_HOURS
        event_time = self._to_local_time(event_time)
        invited_at = self._to_local_time(invited_at)
        if event_time - invited_at < timedelta(hours=self.HOURS_UNTIL_EVENT_IS_SOON):
            return self.REPLY_DEADLINE_SOON_IN_HOURS
        days_until_event = (event_time.date() - invited_at.date()).days
        if days_until_event <= 1:
            return self.REPLY_DEADLINE_DAY_BEFORE_IN_HOURS
        return self.REPLY_DEADLINE_IN_HOURS

    def __enter__(self):
        self.client: BrokerClient = injector.get(BrokerClient)
        return self

    def __exit__(self, type, value, traceback):
        self.client.disconnect()

    def welcome(self, slack_client, user_who_installed):
        self.send_slack_message(
            channel_id=user_who_installed,
            text=self.translator.translate("botWelcome"),
            slack_client=slack_client
        )
        self.send_slack_message(
            channel_id=user_who_installed,
            text=self.translator.translate("adminPanelURLCommand", adminPanelURL=f"{frontend_uri}/admin"),
            slack_client=slack_client
        )
        

    def join_channel(self, slack_client, team_id, channel_id):
        # Log and exit if we were unable to find a channel
        if channel_id is None:
            self.logger.error("Bot cannot join None channel")
            return None

        # Join channel
        join_success = slack_client.join_channel(channel_id)
        # If we were unable to join the channel
        if not join_success:
            self.logger.error("Was unable to join channel %s in team: %s", channel_id, team_id)
            return None
        
        # Send a rpc message to set the channel in db
        set_channel_response = self.client.set_slack_channel(channel_id=channel_id, team_id=team_id)


        if not set_channel_response['success']:
            self.send_slack_message(
                channel_id=channel_id,
                text=self.translator.translate("pizzaChannelError"),
                slack_client=slack_client
            )
            self.logger.error("Was unable to join channel %s", channel_id)
            # Leave the channel we joined after sending the error message to slack
            leave_success = slack_client.leave_channel(channel_id)
            return None
    
        # If there are scheduled events
        elif 'scheduled_events_count' in set_channel_response and set_channel_response['scheduled_events_count'] > 0:
            self.send_slack_message(
                channel_id=channel_id,
                text=self.translator.translate(
                    "pizzaChannelErrorScheduledEvents", 
                    count=set_channel_response['scheduled_events_count']
                ),
                slack_client=slack_client
            )
            leave_success = slack_client.leave_channel(channel_id)
            return None
        

        old_channel = set_channel_response['old_channel_id'] if 'old_channel_id' in set_channel_response else None
        
        # Leave channel if old and new channel isnt the same
        # they can be the same if someone reinstall the app
        if old_channel is not None and channel_id != old_channel:
            leave_success = slack_client.leave_channel(set_channel_response['old_channel_id'])
            # If we were unable to leave the channel, we dont exit function as it isnt critical to leave
            if not leave_success:
                self.logger.error("Was unable to leave channel %s", channel_id)

        return channel_id
    
    def handle_user_joined_channel(self, team_id, user_id, channel_id, slack_client):
        translator = injector.get(Translator)
        slack_installation = self.client.get_slack_installation(team_id=team_id)
        if slack_installation is None or 'channel_id' not in slack_installation:
            self.logger.error("Failed to get slack installation for team %s", team_id)
            return
        if slack_installation['channel_id'] != channel_id:
            return
        
        #TODO: Fix this, shouldnt have to fetch details from slack api for existing users
        user_info = slack_client.get_user_info(user_id=user_id)
        
        self.logger.info(f"User {user_id} joined channel in organization {team_id}")


        user_to_update = {
            'id': user_id,
            'team_id': team_id,
            'active': True,
            'name': user_info['user']['name'],
            'email': user_info['user']['profile']['email']
        }

        response = self.client.update_slack_users(slack_users=[user_to_update])

        updated_users = response['updated_users']
        for user in updated_users:
            self.logger.info("Updated user %s" % user)
        failed_users = response['failed_users']
        for user in failed_users:
            self.logger.warning("Was unable to update %s" % user)

        if response['success']:
            self.send_slack_message(channel_id=user_id, text=translator.translate("userJoinedPizzaChannel"), slack_client=slack_client)

    
    def handle_user_left_channel(self, team_id, user_id, channel_id, slack_client):
        slack_installation = self.client.get_slack_installation(team_id=team_id)
        if slack_installation is None or 'channel_id' not in slack_installation:
            self.logger.error("Failed to get slack installation for team %s", team_id)
            return
        if slack_installation['channel_id'] != channel_id:
            return
        
        scheduled_events = self.client.get_scheduled_events_for_user(team_id=team_id, user_id=user_id)
        
        if scheduled_events == False:
            self.logger.error("Failed to get scheduled events for user %s", user_id)
            return
        
        self.logger.info(f"User {user_id} left channel in organization {team_id}")

        # set non active
        user_to_update = {
            'id': user_id,
            'team_id': team_id,
            'active': False
        }

        self.client.update_slack_users(slack_users=[user_to_update])
        
        # Respond to invited events
        for scheduled_event in scheduled_events:
            rsvp = scheduled_event['responded']
            success = False
            if rsvp == RSVP.not_attending:
                continue
            elif rsvp == RSVP.attending:
                success = self.withdraw_invitation(event_id=scheduled_event['event_id'], slack_id=user_id)
            elif rsvp == RSVP.unanswered:
                success = self.decline_invitation(event_id=scheduled_event['event_id'], slack_id=user_id)
                
            if success:
                # TODO: fix that ts is overwritten by event handler from bakend on RSVP updated. 
                self.send_pizza_invited_but_left_channel(
                    channel_id=scheduled_event['slack_message_channel'], 
                    event_id=scheduled_event['event_id'], 
                    ts=scheduled_event['slack_message_ts'], 
                    slack_client=slack_client, 
                    prev_answer=rsvp
                )
            else:
                self.logger.error("Failed to decline invitation after leaving channel for user %s", user_id)
                
        # Send message to user that they no longer will be invited to events
        self.send_slack_message(
            channel_id=user_id,
            text=self.translator.translate("userLeftPizzaChannel"),
            slack_client=slack_client
        )

    def invite_multiple_if_needed(self):
        events = self.client.invite_multiple_if_needed()
        for event in events:
            slack_client = SlackApi(token=event["bot_token"])
            self.invite_if_needed(event=event, slack_client=slack_client)

    def invite_if_needed(self, event, slack_client):
        self.logger.info("Inviting users for %s", event['event_id'])
        for user_id in event['invited_users']:
            self.send_invitation(
                slack_id=user_id,
                event_id=event['event_id'],
                event_time=event['event_time'],
                slack_client=slack_client
            )

    def send_invitation(self, slack_id, event_id, event_time, slack_client):
        # timestamp (timestamp) is converted to UTC timestamp by psycopg2
        # Convert timestamp to appropriate timestamp
        timestamp = self.translator.format_timestamp(timestamp=event_time)
        deadline = self.get_reply_deadline_in_hours(invited_at=datetime.now(pytz.utc), event_time=event_time)
        # The Slack client raises instead of returning ok: False. Catch it so one
        # failed invitation doesn't stop the rest of the users from being invited
        try:
            slack_message = self.send_pizza_invite(
                channel_id=slack_id,
                event_id=str(event_id),
                datetime=timestamp.strftime("%A %d. %B %H:%M"),
                deadline=deadline,
                slack_client = slack_client
            )
        except SlackApiError as e:
            self.logger.warning("Failed to send invitation to %s: %s", slack_id, e.response['error'])
            return False
        self.logger.info("%s was invited to event on %s" % (slack_id, timestamp))
        self.client.update_invitation(
            slack_id=slack_id,
            event_id=event_id,
            update_values={
                'slack_message': {
                    'ts': slack_message['ts'],
                    'channel_id': slack_message['channel']
                }
            }
        )
        return True

    def send_reminders(self):
        invitations = self.client.get_unanswered_invitations()
        invitations.sort(key=lambda x: x["bot_token"])

        previous_invitation = None
        slack_client = None
        for invitation in invitations:
            if previous_invitation is None or previous_invitation["bot_token"] != invitation["bot_token"]:
                slack_client = SlackApi(token=invitation["bot_token"])
            previous_invitation = invitation
            # The invitation never reached the user, so send it instead of reminding them about it
            if 'slack_message' not in invitation:
                self.send_missing_invitation(invitation=invitation, slack_client=slack_client)
                continue
            # all timestamps (such as reminded_at) gets converted to UTC
            # so comparing it to datetime.now in UTC is correct
            remind_timestamp = datetime.now(pytz.utc) + timedelta(hours =- self.HOURS_BETWEEN_REMINDERS)
            if invitation['reminded_at'] < remind_timestamp:
                try:
                    slack_client.send_slack_message(
                        channel_id=invitation['slack_id'],
                        text=self.translator.translate("eventReminder")
                    )
                except SlackApiError as e:
                    self.logger.warning("Failed to remind %s: %s", invitation['slack_id'], e.response['error'])
                    continue
                was_updated = self.client.update_invitation(
                    slack_id=invitation['slack_id'],
                    event_id=invitation['event_id'],
                    update_values={
                        "reminded_at": datetime.now().isoformat()
                    }
                )
                if was_updated:
                    self.logger.info("%s was reminded about an event." % invitation['slack_id'])
                else:
                    self.logger.warning("failed to update invitation")

    def send_missing_invitation(self, invitation, slack_client):
        # An invitation can be saved without its message ever being sent, e.g. if the bot
        # stopped waiting for the backend's reply or Slack failed to deliver it
        now = datetime.now(pytz.utc)
        # Give invite_if_needed time to send it first
        if invitation['invited_at'] > now - timedelta(minutes=self.MINUTES_BEFORE_INVITATION_IS_MISSING):
            return
        if invitation['event_time'] is None or self._to_local_time(invitation['event_time']) < now:
            return
        self.logger.info("Invitation to %s was never sent. Sending it now." % invitation['slack_id'])
        was_sent = self.send_invitation(
            slack_id=invitation['slack_id'],
            event_id=invitation['event_id'],
            event_time=invitation['event_time'],
            slack_client=slack_client
        )
        if not was_sent:
            return
        # The user got the invitation just now, so the reply deadline and the next reminder start from now
        self.client.update_invitation(
            slack_id=invitation['slack_id'],
            event_id=invitation['event_id'],
            update_values={
                "invited_at": now.isoformat(),
                "reminded_at": now.isoformat()
            }
        )

    def send_event_finalized(self, timestamp, restaurant_name, slack_ids, channel_id, slack_client):
        self.logger.info("Finalizing event %s %s", timestamp, restaurant_name)
        # Convert timestamp to appropriate timestamp
        timestamp = self.translator.format_timestamp(timestamp=timestamp)
        # Create slack @-id-strings
        users = ['<@%s>' % user for user in slack_ids]
        ids_string = ", ".join(users)
        # Get the user to book
        booker = users[0]
        # Get the user to pay
        payer = users[1] if len(users) > 1 else users[0]
        # Send the finalization Slack message
        slack_client.send_slack_message(
            channel_id=channel_id,
            text=self.translator.translate("eventFinalized", user_ids=ids_string, restaurant_name=restaurant_name, time_stamp=timestamp.strftime("%A %d. %B %H:%M"), booker=booker, payer=payer)
        )

    def _join_mentions(self, slack_ids):
        # "<@a>, <@b> og <@c>"
        users = ['<@%s>' % user for user in slack_ids]
        if len(users) <= 1:
            return "".join(users)
        return "%s %s %s" % (", ".join(users[:-1]), self.translator.translate("listConjunction"), users[-1])

    def send_user_withdrew_after_finalization(self, user_id, timestamp, restaurant_name, channel_id, slack_client, remaining_user_ids=None, is_first_withdrawal=True):
        self.logger.info("User %s withdrew from event %s %s", user_id, timestamp, restaurant_name)

        timestamp = self.translator.format_timestamp(timestamp=timestamp)
        time_stamp = timestamp.strftime("%A %d. %B %H:%M")

        if not is_first_withdrawal:
            text = self.translator.translate("userAlsoWithdrew", user_id=user_id, restaurant_name=restaurant_name, time_stamp=time_stamp)
        elif remaining_user_ids:
            text = self.translator.translate("userWithdrewAfterFinalization", user_id=user_id, user_ids=self._join_mentions(remaining_user_ids), restaurant_name=restaurant_name, time_stamp=time_stamp)
        else:
            text = self.translator.translate("userWithdrewAfterFinalizationNoRemaining", user_id=user_id, restaurant_name=restaurant_name, time_stamp=time_stamp)

        # Send message that the user withdrew
        slack_client.send_slack_message(channel_id=channel_id, text=text)
        # Invite more users for the event
        self.invite_multiple_if_needed()

    def send_user_joined_after_withdrawal(self, user_id, missing_count, timestamp, restaurant_name, channel_id, slack_client):
        self.logger.info("User %s joined event %s %s after a withdrawal, %s missing", user_id, timestamp, restaurant_name, missing_count)

        timestamp = self.translator.format_timestamp(timestamp=timestamp)
        joined = self.translator.translate("userJoinedAfterWithdrawal", user_id=user_id, restaurant_name=restaurant_name, time_stamp=timestamp.strftime("%A %d. %B %H:%M"))
        if missing_count > 0:
            status = self.translator.translate("eventStillMissingPeople", missing_count=missing_count)
        else:
            status = self.translator.translate("eventFullAgain")

        slack_client.send_slack_message(channel_id=channel_id, text="%s %s" % (joined, status))

    def auto_reply(self):
        invitations = self.client.get_unanswered_invitations()
        invitations.sort(key=lambda x: x["bot_token"])

        previous_invitation = None
        slack_client = None
        for invitation in invitations:
            if previous_invitation is None or previous_invitation["bot_token"] != invitation["bot_token"]:
                slack_client = SlackApi(token=invitation["bot_token"])
            previous_invitation = invitation
            deadline_in_hours = self.get_reply_deadline_in_hours(invited_at=invitation['invited_at'], event_time=invitation['event_time'])
            deadline = invitation['invited_at'] + timedelta(hours=deadline_in_hours)
            if deadline < datetime.now(pytz.utc):
                was_updated = self.update_invitation_answer(
                    slack_id=invitation['slack_id'],
                    event_id=invitation['event_id'],
                    answer=RSVP.not_attending
                )
                if was_updated:
                    # Update invitation message - remove buttons and tell user it expired
                    if 'slack_message' in invitation:
                        channel_id = invitation['slack_message']['channel_id']
                        ts = invitation['slack_message']['ts']
                        invitation_message = slack_client.get_slack_message(channel_id=channel_id, ts=ts)
                        blocks = invitation_message["blocks"][0:3]
                        self.send_invitation_expired(
                            channel_id=channel_id,
                            ts=ts,
                            old_blocks=blocks,
                            slack_client=slack_client
                        )
                    # Send the user a message that the invite expired
                    slack_client.send_slack_message(
                        channel_id=invitation['slack_id'],
                        text=self.translator.translate("autoReplyNoAttending")
                    )
                    self.logger.info("%s didn't answer. Setting RSVP to not attending." % invitation['slack_id'])
                else:
                    self.logger.warning("failed to update invitation to not attending")

    def clean_up_invitations(self):
        invitations = self.client.get_unanswered_invitations_on_finished_events_and_set_not_attending()
        invitations.sort(key=lambda x: x["bot_token"])

        previous_invitation = None
        slack_client = None
        for invitation in invitations:
            if previous_invitation is None or previous_invitation["bot_token"] != invitation["bot_token"]:
                slack_client = SlackApi(token=invitation["bot_token"])
            previous_invitation = invitation
            # Update invitation message - remove buttons and tell user it expired
            if 'slack_message' not in invitation:
                continue
            channel_id = invitation['slack_message']['channel_id']
            ts = invitation['slack_message']['ts']
            invitation_message = slack_client.get_slack_message(channel_id, ts)
            blocks = invitation_message["blocks"][0:3]
            self.send_invitation_expired(
                channel_id=channel_id,
                ts=ts,
                old_blocks=blocks,
                slack_client=slack_client
            )
            self.logger.info("%s didn't answer and event is finished. Removing accept/decline buttons" % invitation['slack_id'])

    def update_invitation_answer(self, slack_id, event_id, answer: RSVP):
        return self.client.update_invitation(
            slack_id=slack_id,
            event_id=event_id,
            update_values={
                "rsvp": answer
            }
        )

    def accept_invitation(self, event_id, slack_id):
        return self.update_invitation_answer(slack_id=slack_id, event_id=event_id, answer=RSVP.attending)

    def decline_invitation(self, event_id, slack_id):
        return self.update_invitation_answer(slack_id=slack_id, event_id=event_id, answer=RSVP.not_attending)

    def withdraw_invitation(self, event_id, slack_id):
        return self.client.withdraw_invitation(event_id=event_id, slack_id=slack_id)

    def save_image(self, cloudinary_id, slack_id, team_id, title):
        self.client.create_image(cloudinary_id=cloudinary_id, slack_id=slack_id, team_id=team_id, title=title)

    def get_invited_users(self):
        return self.client.get_invited_unanswered_user_ids()
    
    def sync_users_from_organizations(self):
        slack_organizations = self.client.get_slack_organizations()
        for slack_organization in slack_organizations:
            self.sync_users_from_organization(team_id=slack_organization['team_id'], bot_token=slack_organization['bot_token'])

    def sync_users_from_organization(self, team_id, bot_token):
        installation_info = self.client.get_slack_installation(team_id=team_id)
        if installation_info is None:
            self.logger.error("Failed to sync users in workspace %s" % team_id)
            return
        
        channel_id = installation_info['channel_id'] if 'channel_id' in installation_info else None
        if channel_id is None:
            self.logger.info("Cannot sync team %s, channel id not set" % team_id)
            return

        slack_client = SlackApi(token=bot_token)
        
        users_to_update = slack_client.get_users_to_update_by_channel(channel_id=channel_id)
        response = self.client.update_slack_users(users_to_update)

        updated_users = response['updated_users']
        for user in updated_users:
            self.logger.info("Updated user %s" % user)
        failed_users = response['failed_users']
        for user in failed_users:
            self.logger.warning("Was unable to update %s" % user)

    def inform_users_unfinalized_event_got_cancelled(self, time, restaurant_name, slack_data, slack_client):
        self.logger.info("unfinalized event got cancelled")
        for slack_user_data in slack_data:
            slack_id = slack_user_data['user_id']
            # Update invitation message - remove buttons and tell user it has been cancelled
            channel_id = slack_user_data['invitation_message']['channel_id']
            ts = slack_user_data['invitation_message']['ts']
            invitation_message = slack_client.get_slack_message(channel_id=channel_id, ts=ts)
            blocks = invitation_message["blocks"][0:3]
            self.send_invitation_invalidated_event_cancelled(
                channel_id=channel_id,
                ts=ts,
                old_blocks=blocks,
                slack_client=slack_client
            )
            # Send the user a message that the event has been cancelled
            slack_client.send_slack_message(
                channel_id=slack_id,
                text=self.translator.translate("unfinalizedEventCancelled", time_stamp=time.strftime("%A %d. %B %H:%M"))
            )
            self.logger.info("Informed user: %s" % slack_id)

    def inform_users_finalized_event_got_cancelled(self, time, restaurant_name, slack_data, channel_id, slack_client):
        # Send the users a message in the pizza channel that the event has been cancelled
        slack_user_ids = [user['user_id'] for user in slack_data]
        users = ['<@%s>' % user_id for user_id in slack_user_ids]
        ids_string = ", ".join(users)
        self.logger.info("finalized event got cancelled for users %s" % ", ".join(slack_user_ids))
        slack_client.send_slack_message(
            channel_id=channel_id,
            text=self.translator.translate("finalizedEventCancelled", user_ids=ids_string, restaurant_name=restaurant_name, time_stamp=time.strftime("%A %d. %B %H:%M"))
        )
        # Update invitation message - remove buttons and tell user it has been cancelled
        for slack_user_data in slack_data:
            user_channel_id = slack_user_data['invitation_message']['channel_id']
            ts = slack_user_data['invitation_message']['ts']
            invitation_message = slack_client.get_slack_message(channel_id=user_channel_id, ts=ts)
            blocks = invitation_message["blocks"][0:3]
            self.send_invitation_invalidated_event_cancelled(
                channel_id=user_channel_id,
                ts=ts,
                old_blocks=blocks,
                slack_client=slack_client
            )

    def inform_users_unfinalized_event_got_updated(self, old_time, time, old_restaurant_name, restaurant_name, slack_ids, slack_client):
        self.logger.info("unfinalized event got updated")
        for slack_id in slack_ids:
            slack_client.send_slack_message(
                channel_id=slack_id,
                text=self.translator.translate("unfinalizedEventUpdate", old_time_stamp=old_time.strftime("%A %d. %B %H:%M"), time_stamp=time.strftime("%A %d. %B  %H:%M"))
            )
            self.logger.info("Informed user: %s" % slack_id)

    def inform_users_finalized_event_got_updated(self, old_time, time, old_restaurant_name, restaurant_name, slack_ids, channel_id, slack_client):
        users = ['<@%s>' % user for user in slack_ids]
        ids_string = ", ".join(users)
        self.logger.info("finalized event got updated for users %s" % ", ".join(slack_ids))
        slack_client.send_slack_message(
            channel_id=channel_id,
            text=self.translator.translate("finalizedEventUpdate", user_ids=ids_string, old_restaurant_name=old_restaurant_name, old_time_stamp=old_time.strftime("%A %d. %B %H:%M"),restaurant_name=restaurant_name, time_stamp=time.strftime("%A %d. %B  %H:%M"))
        )

    def send_slack_message(self, channel_id, text, slack_client, blocks=None, thread_ts=None):
        return slack_client.send_slack_message(channel_id=channel_id, text=text, blocks=blocks, thread_ts=thread_ts)

    def update_slack_message(self, channel_id, ts, slack_client, text=None, blocks=None):
        return slack_client.update_slack_message(channel_id, ts, text, blocks)

    def _pizza_invitation_body(self, time_stamp, deadline):
        body = self.translator.translate("pizzaInvitationBody", time_stamp=time_stamp, deadline=deadline)
        # Shortened deadline because the event is close, so let the user know we need a quick answer
        if deadline < self.REPLY_DEADLINE_IN_HOURS:
            body = "%s %s" % (self.translator.translate("pizzaInvitationUrgent"), body)
        return body

    def send_pizza_invite(self, channel_id, event_id, datetime, deadline, slack_client):
        top_level_title_text = self.translator.translate("topLevelPizzaInvitation", time_stamp=datetime)
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": self.translator.translate("pizzaInvitationHeader")
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": self._pizza_invitation_body(time_stamp=datetime, deadline=deadline)
                }
            },
            {
                "type": "divider"
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": self.translator.translate("pizzaInvitationAttendButton")
                        },
                        "value": event_id,
                        "action_id": "rsvp_yes",
                    },
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": self.translator.translate("pizzaInvitationNoAttendButton")
                        },
                        "value": event_id,
                        "action_id": "rsvp_no",
                    }
                ]
            }
        ]
        return slack_client.send_slack_message(channel_id=channel_id, text=top_level_title_text, blocks=blocks)

    def clean_blocks(self, blocks):
        for block in blocks:
            del block["block_id"]
            if "text" in block and "emoji" in block["text"]:
                del block["text"]["emoji"]
        return blocks

    def send_pizza_invite_loading(self, channel_id, ts, old_blocks, event_id, slack_client):
        self.logger.info('updating invitation message to LOADING for %s, %s' % (channel_id, event_id))
        new_blocks = [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": self.translator.translate("inviteLoading")
                }
            }
        ]
        blocks = old_blocks + new_blocks
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)

    def send_pizza_invite_not_among_invited_users(self, channel_id, ts, old_blocks, event_id, slack_client):
        self.logger.info('updating invitation message to not among invited for %s, %s' % (channel_id, event_id))
        new_blocks = [
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": self.translator.translate("inviteNotAmongUsers")
                }
            }
        ]
        blocks = old_blocks + new_blocks
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)

    def send_update_pizza_invite_attending(self, channel_id, ts, event_id, slack_client):
        self.logger.info('updating invitation message to attending for %s, %s' % (channel_id, event_id))
        invitation_message = slack_client.get_slack_message(channel_id, ts)
        blocks = invitation_message["blocks"][0:3]
        self.send_pizza_invite_answered(
            channel_id=channel_id,
            ts=ts,
            event_id=event_id,
            old_blocks=blocks,
            attending=True,
            slack_client = slack_client
        )

    def send_update_pizza_invite_not_attending(self, channel_id, ts, event_id, slack_client):
        self.logger.info('updating invitation message to not_attending for %s, %s' % (channel_id, event_id))
        invitation_message = slack_client.get_slack_message(channel_id, ts)
        blocks = invitation_message["blocks"][0:3]
        self.send_pizza_invite_answered(
            channel_id=channel_id,
            ts=ts,
            event_id=event_id,
            old_blocks=blocks,
            attending=False,
            slack_client = slack_client
        )

    def send_update_pizza_invite_unanswered(self, channel_id, ts, event_id, slack_client):
        self.logger.info('updating invitation message to unanswered for %s, %s' % (channel_id, event_id))
        invitation_message = slack_client.get_slack_message(channel_id, ts)
        blocks = invitation_message["blocks"][0:3]
        old_blocks = self.clean_blocks(blocks)
        new_blocks = [{
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": self.translator.translate("pizzaInvitationAttendButton")
                    },
                    "value": str(event_id),
                    "action_id": "rsvp_yes",
                },
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": self.translator.translate("pizzaInvitationNoAttendButton")
                    },
                    "value": str(event_id),
                    "action_id": "rsvp_no",
                }
            ]
        }]
        blocks = old_blocks + new_blocks
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)

    def send_pizza_invite_answered(self, channel_id, ts, event_id, old_blocks, attending, slack_client):
        old_blocks = self.clean_blocks(old_blocks)
        new_blocks_common = [
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": self.translator.translate("pizzaInviteAnswerAttend") if attending else self.translator.translate("pizzaInviteAnswerNoAttend") ,
                }
            }
        ]
        new_blocks_yes = [
            {
                "type": "divider"
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": self.translator.translate("unsubscribeBody")
                },
                "accessory": {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": self.translator.translate("unsubscribeButton")
                    },
                    "value": str(event_id),
                    "action_id": "rsvp_withdraw"
                }
            }
        ]
        blocks = old_blocks + new_blocks_common
        if attending:
            blocks += new_blocks_yes
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)

    def send_invitation_invalidated_event_cancelled(self, channel_id, ts, old_blocks, slack_client):
        old_blocks = self.clean_blocks(old_blocks)
        new_blocks = [
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": self.translator.translate("invalidatedEventCancelled")
                }
            }
        ]
        blocks = old_blocks + new_blocks
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)

    def send_invitation_expired(self, channel_id, ts, old_blocks, slack_client):
        old_blocks = self.clean_blocks(old_blocks)
        new_blocks = [
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": self.translator.translate("invitationExpired")
                }
            }
        ]
        blocks = old_blocks + new_blocks
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)

    def send_pizza_invite_withdraw(self, channel_id, ts, old_blocks, slack_client):
        old_blocks = self.clean_blocks(old_blocks)
        new_blocks = [
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": self.translator.translate("inviteWithdrawn")
                }
            }
        ]
        blocks = old_blocks + new_blocks
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)

    def send_pizza_invite_withdraw_failure(self, channel_id, ts, old_blocks, slack_client):
        old_blocks = self.clean_blocks(old_blocks)
        new_blocks = [
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": self.translator.translate("inviteWithdrawnFailure")
                }
            }
        ]
        blocks = old_blocks + new_blocks
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)
    

    def send_pizza_invited_but_left_channel(self, channel_id, ts, slack_client, event_id, prev_answer: RSVP):
        self.logger.info('user left and sent message of widthdrawal for %s, %s' % (channel_id, event_id))
        invitation_message = slack_client.get_slack_message(channel_id, ts)
        blocks = invitation_message["blocks"][0:3]
        new_blocks = [
            {
                "type": "section",
                "text": {
                    "type": "plain_text",
                    "text": self.translator.translate("invitedButLeftChannelWithdrawn") if prev_answer == RSVP.attending else self.translator.translate("invitedButLeftChannelUnanswered")
                }
            }
        ]
        blocks = blocks + new_blocks
        return slack_client.update_slack_message(channel_id=channel_id, ts=ts, blocks=blocks)
