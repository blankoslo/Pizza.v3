from marshmallow import fields, Schema

class UserWithdrewAfterFinalizationEventSchema(Schema):
    event_id = fields.UUID(required=True)
    slack_id = fields.Str(required=True)
    # Users still attending after the withdrawal
    slack_ids = fields.List(fields.Str(), required=True)
    # True if the event was full when the user withdrew, False if someone else already withdrew before
    is_first_withdrawal = fields.Boolean(required=True)
    timestamp = fields.DateTime(required=True)
    restaurant_name = fields.Str(required=True)
    team_id = fields.Str(required=True)
    bot_token = fields.Str(required=True)
    channel_id = fields.Str(required=True)
