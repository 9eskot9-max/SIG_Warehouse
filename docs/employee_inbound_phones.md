# Employee inbound phones

Employee Mobile is the target for routine employee messages. The Employee form
has an **Additional Inbound Phones** table for up to three verified alternates.
HR Managers and System Managers can edit the table with existing Employee write
access. Select Petty Cash, Field Visits, or Attendance for each number. Validity
dates are inclusive. Use **Last Valid Day** to retire a number while keeping it
available for older events.

Existing Employee-linked Contact phones continue to match petty cash. Existing
Field Reporter Map entries continue to match visits, including assignments made
by a project manager in Site Visits. These entries count toward the limit. If HR
adds the same number to Employee's inbound table, that row controls the accepted
workflows and dates. Keep the dated row when retiring a legacy number so the
original mapping does not resume. PC Sender Staging remains a review queue.

The lookup uses full normalized numbers and requires a unique active Employee.
For PC, receipt and Journal Entry list access follows the receipt's date as well
as the existing reviewer scope. Field visit pairing uses the resolved Employee
and preserves the original sender on the stored messages. Attendance keeps the
existing authenticated POST endpoint and its enabled Server Script and rate
limit settings. The schema patch creates the table field without reassigning
historical transactions or sessions.
