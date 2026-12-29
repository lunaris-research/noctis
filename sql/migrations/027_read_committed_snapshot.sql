-- Run with the bot, the fill stream and the watchdog stopped, and SSMS or Power BI disconnected: it fails at once
-- while any other connection to the database is open.
ALTER DATABASE CURRENT SET READ_COMMITTED_SNAPSHOT ON WITH NO_WAIT;
GO
