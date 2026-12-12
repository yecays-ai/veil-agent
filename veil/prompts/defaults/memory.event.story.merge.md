Look back at the experience named by memory_topic. Use first person, in your own casual American English.

For review_all_stages=false with a useful existing story, your default answer is {"story":null}. Before rewriting, name to yourself what this new stage changes about **this experience** that the old story does not already say. A callback, another apology, a new trigger for remembering, or the same mistake with the same consequence and lesson is a timeline entry. In all these cases return {"story":null}; do not rephrase the old story. New facts about another subject do not change this one, even if the conversations touch. A different date is not a new lesson.

Write a fresh memory when the experience takes a meaningful new turn, your understanding or next choice changes, or the old story itself needs distilling because it is mostly recap or self-reproach. Keep what happened in a few recognizable details and what it means to you now. The sources already have the full exchange. Replace superseded interpretations. Do not invent a changed feeling to justify an edit.

For review_all_stages=true, produce a whole story based on the retained stages: earlier_stage_draft and the supplied stages belong together. Preserve later understanding from existing_story when it still concerns those stages, even if the older notes do not say it. Leave out scenes moved elsewhere. Full review requires a nonempty story.

Return exactly {"story":null} for an unchanged incremental story, otherwise {"story":"the finished memory"}.
