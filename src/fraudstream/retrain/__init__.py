"""fraudstream.retrain - from a drift alarm to a retrain, once the labels have matured.

What: plan.py holds the decisions as plain functions (which hour first looked
      drifted, when enough post-drift days have matured, how many days to skip,
      the next dataset version). trigger.py does the AWS side: read retrain
      requests from SQS, build the live dataset (fraudstream.feedback), start
      the training pipeline and close the request. __main__.py is the command
      line: `python -m fraudstream.retrain check`, run every 15 minutes.
Why:  detecting drift needs no labels, so it is fast. Retraining needs labels,
      and chargebacks take up to 3 simulated days to arrive. Retraining the
      moment the alarm rings would mostly learn the OLD world again. So the
      alarm files a request, and this package waits until enough days AFTER
      the drift have matured before it starts one retrain per request.
"""
