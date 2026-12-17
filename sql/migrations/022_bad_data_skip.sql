SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;
GO

-- Before shadow, so the labeler never makes a label from a signal decided on bad candles.
INSERT INTO skip_reasons (skip_reason_id, code, [description], [priority])
VALUES (27, 'bad_data', 'The candles behind this buy were bad', 5);
GO
