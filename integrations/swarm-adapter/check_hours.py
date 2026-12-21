"""An example check for a result form: a finding's closing hour must come after its opening hour.

The bridge gives it one JSON object on stdin. `text` is the exact text that would be posted and `payload` is
its digest. The answer repeats `payload`, so it is about that text and no other. It says `valid`, or names the
field that is wrong. A crash, a non-zero exit or any other answer means the bridge sends nothing.
"""

import json
import sys

asked = json.load(sys.stdin)
fields = json.loads(asked["text"]).get("fields")  # a result of kind `none` or `contested` has none
answer = {"payload": asked["payload"], "valid": fields is None or fields["opens"] < fields["closes"]}
if not answer["valid"]:
    answer["field"] = "fields.closes"
print(json.dumps(answer))
