from src.broker.handlers import MessageHandler
from src.broker.schemas.user_joined_after_withdrawal_event import UserJoinedAfterWithdrawalEventSchema
from src.api.bot_api import BotApi
from src.injector import injector
from src.api.slack_api import SlackApi

@MessageHandler.handle('user_joined_after_withdrawal', UserJoinedAfterWithdrawalEventSchema)
def join_after_withdrawal(event: dict):
    with injector.get(BotApi) as ba:
        slack_client = SlackApi(token = event['bot_token'])
        ba.send_user_joined_after_withdrawal(
            user_id=event['slack_id'],
            missing_count=event['missing_count'],
            timestamp=event['timestamp'],
            restaurant_name=event['restaurant_name'],
            channel_id=event['channel_id'],
            slack_client=slack_client
        )
