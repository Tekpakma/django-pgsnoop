# Outbox, async and observability

::: pgsnoop.outbox
    options:
      members:
        - enqueue
        - process_batch
        - drain
        - BatchResult
        - lag
        - OutboxLag

::: pgsnoop.aio
    options:
      members:
        - aclose

::: pgsnoop.observability
    options:
      members:
        - search_completed
        - SearchStats
