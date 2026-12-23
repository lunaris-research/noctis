SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

ALTER TABLE watchlist_history DROP CONSTRAINT ck_watchlist_history_rejected_by;
GO

ALTER TABLE watchlist_history ADD
    CONSTRAINT ck_watchlist_history_rejected_by CHECK (
        ([source] = 'rejected' AND rejected_by IS NOT NULL
            AND rejected_by IN ('price', 'change', 'relative_volume', 'float', 'lookup_failed', 'out_of_time',
                                'no_ratio'))
        OR ([source] <> 'rejected' AND rejected_by IS NULL));
GO
