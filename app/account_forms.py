# Change-password form shared by all three roles: the old password is required, the new password is 8-128 characters, and the two new entries must match; identity is verified server-side.
from flask_wtf import FlaskForm
from wtforms import PasswordField, SubmitField
from wtforms.validators import EqualTo, InputRequired, Length


class PasswordForm(FlaskForm):
    current_password = PasswordField("Current password", validators=[InputRequired(), Length(max=128)])
    new_password = PasswordField("New password", validators=[InputRequired(), Length(min=8, max=128)])
    confirm = PasswordField("Confirm new password", validators=[InputRequired(), EqualTo("new_password", message="Passwords must match.")])
    submit = SubmitField("Change password")
