from marshmallow import fields, Schema

class UserJoinedAfterWithdrawalEventSchema(Schema):
    event_id = fields.UUID(required=True)
    slack_id = fields.Str(required=True)
    # How many more attendees are needed before the event is full again (0 means it's full)
    missing_count = fields.Integer(required=True)
    timestamp = fields.DateTime(required=True)
    restaurant_name = fields.Str(required=True)
    team_id = fields.Str(required=True)
    bot_token = fields.Str(required=True)
    channel_id = fields.Str(required=True)
