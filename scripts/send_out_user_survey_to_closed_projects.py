#!/bin/env python3

# Author: Martin D, NBIS

# make the parent directory available for imports, to be able to import Redmine_apis.py there
import sys
from pathlib import Path
lib_dir = Path(__file__).parent.parent / "lib"
sys.path.append(str(lib_dir))

from Redmine_apis import Redmine_server_api
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import make_msgid
from pprint import pprint
import argparse
import base64
import datetime
import logging
import os
import pdb
import smtplib
import time
import yaml
import jinja2

# save start time for log file name
start_time = datetime.datetime.now().strftime("%y%m%d-%H%M%S")

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# create jinja2 tempate
email_template_text = """Thank you for using NBIS{{ nbis_subunit_name }} support recently in your project '{{ project_name }}'. To help us improve our services, we kindly ask that you fill out a short, ~2 minutes, anonymous survey.

Survey link:  {{ form_url }}

If someone else was the main contact with NBIS for your project, please feel free to get their input on any question where applicable.
Thanks in advance and have a nice day!

Best regards,
NBIS Support Team
"""

email_template = jinja2.Template(email_template_text)

# HTML version of the email (the plain text above is kept as the fallback part)
email_template_dir = Path(__file__).parent / "email_templates"
html_template = jinja2.Environment(
    loader=jinja2.FileSystemLoader(email_template_dir),
    autoescape=True,  # project names come from Redmine, escape them
).get_template("user_survey.html.j2")
logo_bytes = (email_template_dir / "nbis_logo.png").read_bytes()


def build_survey_email(project_name, nbis_subunit_name, form_url, logo_cid):
    """Return a multipart/related message (text + HTML alternatives, inline logo)."""
    template_vars = dict(project_name=project_name, nbis_subunit_name=nbis_subunit_name, form_url=form_url)
    text_body = email_template.render(**template_vars)
    html_body = html_template.render(**template_vars, logo_src=f"cid:{logo_cid[1:-1]}")

    alternative = MIMEMultipart('alternative')
    alternative.attach(MIMEText(text_body, 'plain', 'utf-8'))
    alternative.attach(MIMEText(html_body, 'html', 'utf-8'))

    msg = MIMEMultipart('related')
    msg.attach(alternative)
    logo = MIMEImage(logo_bytes, 'png')
    logo.add_header('Content-ID', logo_cid)
    logo.add_header('Content-Disposition', 'inline', filename='nbis_logo.png')
    msg.attach(logo)
    return msg, text_body

# load arguments
parser = argparse.ArgumentParser()
parser.add_argument('-c', '--config', help='Path to the YAML config file (required unless --preview is used)')
parser.add_argument('-s', '--start-date', help='Start date in YYYY-MM-DD format')
parser.add_argument('-e', '--end-date', help='End date in YYYY-MM-DD format')
parser.add_argument('-i', '--issue-id', help='If set, only process these specific issue IDs (comma-separated)', default=None)
parser.add_argument('-f', '--form-url', help='URL to the survey form', default='https://nbis.typeform.com/to/MzYPp6F7')
parser.add_argument('-d', '--dry-run', action='store_true', help='Dry run mode, do not send emails or update issues')
parser.add_argument('-n', '--nbis-subunit-name', help='Name of the NBIS subunit to include in the email (e.g., "Core Facilities", "Data Management")', default=None)
parser.add_argument('-v', '--verbose', action='store_true', help='Enable verbose output')
parser.add_argument('-p', '--preview', metavar='HTML_FILE', help='Write a preview of the HTML email to this file and exit (no Redmine or SMTP access needed)')
args = parser.parse_args()

nbis_subunit_suffix = f" {args.nbis_subunit_name}" if args.nbis_subunit_name else ""

if args.preview:
    preview_html = html_template.render(
        project_name="Example project: single-cell RNA-seq analysis of zebrafish development",
        nbis_subunit_name=nbis_subunit_suffix,
        form_url=args.form_url,
        logo_src="data:image/png;base64," + base64.b64encode(logo_bytes).decode('ascii'),
    )
    Path(args.preview).write_text(preview_html, encoding='utf-8')
    logger.info(f'Preview written to {args.preview}')
    sys.exit(0)

if not args.config:
    parser.error('the following arguments are required: -c/--config')

if args.verbose:
    logger.setLevel(logging.DEBUG)

if args.dry_run:
    logger.info('Dry run mode enabled, no emails will be sent and no issues will be updated')

# checking that either start and end date are both set, or issue id is set
if not ((args.start_date and args.end_date) or (args.issue_id)):
    logger.error('Either start and end date must be provided, or a list of issue IDs must be provided')
    sys.exit(1)
elif args.start_date and args.end_date and args.issue_id:
    logger.error('Either start and end date must be provided, or a list of issue IDs must be provided, not both')
    sys.exit(1)

# Load Redmine credentials from YAML config file
logger.debug(f'Loading config from {args.config}')
with open(args.config, 'r') as config_file:
    config = yaml.safe_load(config_file)

# create redmine utils object
logger.debug('Creating Redmine server API object')
redmine = Redmine_server_api(config)

# format list of issue IDs if provided
if args.issue_id:
    issue_ids = [ int(issue_id.strip()) for issue_id in args.issue_id.split(',') ]
    logger.info(f'Processing specific issue IDs: {issue_ids}')
    resolved_issues = []
    for issue_id in issue_ids:
        logger.debug(f'Fetching issue ID {issue_id}')
        issue = redmine.fetch_issue(issue_id)
        if not issue:
            logger.warning(f'Issue ID {issue_id} not found, skipping')
            continue
        resolved_issues.append(issue)

# else, find issues to send survey for, unless a list of issue IDs is provided
else:

    # fetch all projects
    logger.info('Fetching all projects from Redmine')
    redmine_projects = redmine.get_all_projects()

    # get id of nbis project
    logger.debug('Finding project IDs of projects that should get sent to')
    redmine_project_ids = [ proj['id'] for proj in redmine_projects if proj['name'] in ['Test project', 'National Bioinformatics Support', 'Long-term Support'] ]

    # fetch all issues with logged time entries
    logger.info('Fetching all issues that might have been closed or resolved in the requested interval, and that are marked for survey')
    issues = []
    for redmine_project_id in redmine_project_ids:
        logger.debug(f'Project ID: {redmine_project_id}')
#        issues += redmine.get_all_project_issues(redmine_project_id, status_id=3, extra_params={'updated_on': f'>={args.start_date}', 'cf_22': '1', 'tracker_id': '3'})  # status_id 3 = Resolved, tracker_id=3 (Support)
        issues += redmine.get_all_project_issues(redmine_project_id, status_id=5, extra_params={'updated_on': f'>={args.start_date}', 'cf_22': '1', 'tracker_id': '3', 'include': 'relations'}) # status_id 5 = Closed, tracker_id=3 (Support)
        issues += redmine.get_all_project_issues(redmine_project_id, status_id=9, extra_params={'updated_on': f'>={args.start_date}', 'cf_22': '1', 'tracker_id': '3', 'include': 'relations'}) # status_id 9 = Output pending, tracker_id=3 (Support)
    issues_by_id = { issue['id']: issue for issue in issues }

    # go through all issues with status resolved and check if they were resolved in the requested interval
    logger.info('Keeping only non-DM issues that were resolved or output pending in the requested interval')
    resolved_issues = []
    found = False
    for issue in issues:

        issue_url = f"{redmine.baseurl}/issues/{issue['id']}"

        if issue['subject'].startswith('[DM]'):
            logger.debug(f'Skipping issue {issue['project']['name']} : {issue["id"]} as it is a DM issue ({issue_url})')
            continue

        # remove issues that have a preceding issue
        has_preceding_issue = False
        for related_issue in issue.get('relations'):
            if related_issue['relation_type'] == 'precedes':
                logger.debug(f"Skipping issue {issue['project']['name']} : {issue['id']} as it has a preceding issue {related_issue['issue_id']} ({issue_url})")
                has_preceding_issue = True
                break
        if has_preceding_issue:
            continue

        # fetch the journal entries for the issue
        journals = redmine.get_issue_journals(issue['id'])
        
        # find the journal entry that changed the status to resolved or closed
        for journal in reversed(journals):
            for detail in journal['details']:
                if detail['name'] == 'status_id' and detail['new_value'] in ['9', '5']:  # 3 = resolved, 5 = closed, 9 = output pending
                    change_date = datetime.datetime.strptime(journal['created_on'], '%Y-%m-%dT%H:%M:%SZ').date()
                    if change_date >= datetime.datetime.strptime(args.start_date, '%Y-%m-%d').date() and change_date <= datetime.datetime.strptime(args.end_date, '%Y-%m-%d').date():
                        found = True # set to break the outer loop as well
                        resolved_issues.append(issue)
                        logger.debug(f"Issue {issue['project']['name']} : {issue['id']} resolved on {change_date} ({issue_url})")
                    break
            # break the outer loop if close/resolve found
            if found:
                found = False
                break


# print out the PI email and url to the issue
if args.verbose:
    logger.debug('Issues to send survey for:')
    for issue in resolved_issues:
        custom_fields = { cf['id']: cf['value'] for cf in issue.get('custom_fields', []) }
        pi_email = custom_fields.get(18) 
        issue_url = f"{redmine.baseurl}/issues/{issue['id']}"
        logger.debug(f"{pi_email}\t{issue_url}")

# open log file for sending emails
if not args.dry_run:
    send_log_file = open(f"send_log.{start_time}.log", 'w')

    # write command to log file
    send_log_file.write(f"Command: {' '.join(sys.argv)}\n")

# send out the survey emails
logger.info('Starting to send out survey emails')
for issue in resolved_issues:

    # get all custom fields as a dict
    custom_fields = { cf['id']: cf['value'] for cf in issue.get('custom_fields', []) } 
    issue_url = f"{redmine.baseurl}/issues/{issue['id']}"

    # skip issues that have custom filed 22 (send survey) set to 0
    send_survey = custom_fields.get(22) # custom field 22 = send survey
    if send_survey != '1':
        logger.debug(f'Skipping issue {issue['project']['name']} : {issue["id"]} as send survey custom field is not set to 1 ({issue_url})')
        continue

    pi_email = custom_fields.get(18) # custom field 18 = PI email
    if not pi_email:
        logger.warning(f'{issue['project']['name']} - {issue["id"]}: No PI email found, skipping ({issue_url})')
        continue

    # prepare email (plain text + HTML with inline logo)
    msg, email_body = build_survey_email(project_name=issue['subject'], nbis_subunit_name=nbis_subunit_suffix, form_url=args.form_url, logo_cid=make_msgid(domain='nbis.se'))

    # send email
    email_subject = f"NBIS{nbis_subunit_suffix} User Survey - Feedback for '{issue['subject']}'"
    logger.debug(f'Preparing to send email to {pi_email} for issue {issue["id"]}')
    logger.debug(f'Email subject: {email_subject}')
    logger.debug(f'Email body:\n{email_body}')
    msg['Subject'] = email_subject
    # add a from address with a name
    msg['From'] = f"NBIS Support System <{config['smtp_user']}>"
    msg['To'] = pi_email
    with smtplib.SMTP(config['smtp_host'], config['smtp_port']) as server:
        server.starttls()
        server.login(config['smtp_user'], config['smtp_password'])
        if args.dry_run:
            logger.info(f'DRY RUN: {issue['project']['name']} - {issue["id"]}: Email not sent to {pi_email} ({issue_url})')
        else:
            server.sendmail(msg['From'], [msg['To']], msg.as_string())
            logger.info(f'{issue['project']['name']} - {issue["id"]}: Email sent to {pi_email} ({issue_url})')
            send_log_file.write(f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\t{issue['project']['name']} - {issue["id"]}\t{pi_email}\t{issue_url}\n")

    # update the issue description to add a note about survey sent, and disable send survey custom field (cf_22) to 0
    if not args.dry_run:
        # add a note about survey sent to the issue and which date
        logger.debug(f'Updating issue {issue["id"]} to add note about survey sent.')
        redmine.update_issue_description(issue, f"{issue['description']}\n\nSurvey email sent to {pi_email} on {datetime.datetime.now().strftime('%Y-%m-%d')}.")
        logger.debug(f'Disabling send survey custom field for issue {issue["id"]}.')
        redmine.update_issue_custom_field(issue, 22, '0')  # custom field 22 = send survey
        logger.info(f'{issue['project']['name']} - {issue["id"]}: Added note about survey sent and disable send survey custom field.')
#    else:
#        logger.info(f'DRY RUN: Issue {issue['project']['name']} : {issue["id"]} not updated to add note about survey sent or disable send survey custom field.')

    #sys.exit(0)
    # wait for a bit to avoid overwhelming the email server
    #time.sleep(1)

logger.info('All survey emails sent')

if not args.dry_run:
    send_log_file.close()
    logger.info(f'Send log file written to send_log.{start_time}.log')

logger.info('Script completed successfully')
# end of script







