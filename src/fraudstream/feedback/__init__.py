"""fraudstream.feedback - the feedback loop's training data: what really happened, labelled late.

What: builder.py joins one live session's scored archive (every transaction
      the system saw) with the chargeback feed (the fraud labels that arrive
      days later) and writes a labelled dataset version (live/vN) in the same
      shape as the generated datasets. __main__.py is the command line:
      `python -m fraudstream.feedback build ...`.
Why:  when the world drifts, the model must relearn from the NEW world - and
      the only honest answers for the new world are the chargebacks that came
      back for those exact transactions.
"""
