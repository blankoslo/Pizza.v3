from marshmallow import fields, Schema

class FinalizationEventEventSchema(Schema):
    is_finalized = fields.Boolean(required=True)
    # No longer sent or used, kept so messages from an older backend still load. Remove after next release
    is_refinalization = fields.Boolean(load_default=False)
    event_id = fields.UUID(required=True)
    timestamp = fields.DateTime(required=True)
    restaurant_name = fields.Str(required=True)
    slack_ids = fields.List(fields.Str(), required=True)
    team_id = fields.Str(required=True)
    bot_token = fields.Str(required=True)
    channel_id = fields.Str(required=True)
