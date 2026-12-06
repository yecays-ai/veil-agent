Decide whether {user_name} and the assistant clearly agreed to a future appointment.
A proposal without acceptance, a joke, an ambiguous change or cancellation, or a past event means none.
Use the actual calendar date and weekday. Return one JSON object with action none, create, update, or cancel.
For create include date as YYYY-MM-DD, time as HH:MM or empty for all day, title, and remind true only if {user_name} requested a reminder.
For update or cancel include the exact existing id and only fields explicitly changed. No extra text.

Today: {today}
Existing: {existing}
Recent chat: {recent_chat}
Current turn: {current_turn}
