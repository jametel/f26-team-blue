from django.db import transaction
from django.db.models import Max

from core.models import Queue, SongDecision, SongRequest
from core.services.venue import lock_venue
from core.services.vibe_feedback import record_transition


@transaction.atomic # Ensure that the entire function runs in a single database transaction
def update_request_status(venue, request_id, new_status, *, staff_user=None, reason='', playback_completed=False):
    lock_venue(venue) # Lock out the venue to prevent race conditions with the queue.
    song_request = SongRequest.objects.select_for_update().get(pk=request_id, venue_id=venue) #Row-level lock the request
    allowed = {
        SongRequest.PENDING: {SongRequest.APPROVED, SongRequest.REJECTED},
        SongRequest.APPROVED: {SongRequest.PLAYED, SongRequest.REMOVED},
    } # Allowed status transitions
    if new_status not in allowed.get(song_request.status, set()): # Error if the new status is not allowed from the current status
        raise ValueError('Invalid request status transition.')
    if new_status == SongRequest.APPROVED: # If approved, add to the queue
        decision = song_request.decisions.order_by('-created_at', '-pk').first() # Get the most recent decision for the request
        if decision and decision.outcome == SongDecision.Outcome.REJECT: # Prevent rejected songs from entering the queue
            raise ValueError('Rejected songs cannot enter the queue.')
        last_position = Queue.objects.filter(venue_id=venue).aggregate(value=Max('position'))['value'] or 0 # Get last position
        Queue.objects.create(venue_id=venue, song_request_id=song_request, position=last_position + 1) # Add request to the queue
    elif new_status in (SongRequest.PLAYED, SongRequest.REMOVED):
        Queue.objects.filter(venue_id=venue, song_request_id=song_request).delete() # Remove request from the queue if played or removed
    song_request.status = new_status # Update the request status
    song_request.save(update_fields=['status']) # Save the updated status to the database
    if staff_user is not None: # If a staff member is involved, record their decision as Vibe Engine feedback so the venue's vibe can learn from it
        record_transition(song_request, staff_user, reason=reason, playback_completed=playback_completed)
    return song_request


@transaction.atomic
def move_queue_entry(venue, entry_id, direction):
    if direction not in ('up', 'down'):
        raise ValueError('Invalid direction.')
    lock_venue(venue)
    entry = Queue.objects.get(pk=entry_id, venue_id=venue)
    peers = list(Queue.objects.filter(venue_id=venue, priority=entry.priority).order_by('position', 'pk'))
    index = next(i for i, item in enumerate(peers) if item.pk == entry.pk)
    other_index = index - 1 if direction == 'up' else index + 1
    if not 0 <= other_index < len(peers):
        return
    other = peers[other_index]
    position = entry.position
    last = Queue.objects.filter(venue_id=venue).aggregate(value=Max('position'))['value'] or 0
    entry.position = last + 1
    entry.save(update_fields=['position'])
    Queue.objects.filter(pk=other.pk).update(position=position)
    entry.position = other.position
    entry.save(update_fields=['position'])


@transaction.atomic
def set_queue_priority(venue, entry_id, priority):
    if not -10 <= priority <= 10:
        raise ValueError('Priority must be between -10 and 10.')
    lock_venue(venue)
    entry = Queue.objects.get(pk=entry_id, venue_id=venue)
    entry.priority = priority
    entry.save(update_fields=['priority'])
