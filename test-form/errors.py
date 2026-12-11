class Unavailable(Exception):
    """Provider definitively rejected contact; safe to try next channel."""
class Offline(Unavailable):
    """Our connection is down: nothing was sent and the contact was not checked."""
class Uncertain(Exception):
    """Stop: provider outcome is not known."""
