"""CLI orchestration. Preview is the default; --send explicitly enables delivery."""
import argparse
import json
import os
import smtplib
import sys
import time
from pathlib import Path
import settings
from .storage import State, atomic_json, recipient_key
from .http import HttpClient
from .sources import Collector
from .matching import match_profiles,merge_jobs
from .locations import matching_locations
from .delivery import configuration,build_email,send_email,Gmail,MailError
from .semantic import classify


def ranked(jobs):
    return sorted(jobs,key=lambda j:(-j['score'],-(j.get('posted') or 0),j['url']))


def within_window(job,now):
    stamp=job.get('posted')
    if not stamp and os.environ.get('JOB_ALERTS_DATED_ONLY')!='true':
        stamp=job.get('last_seen') or job.get('first_seen')
    return bool(stamp and now-settings.HOURS_LOOKBACK*3600<=stamp<=now)


def pending_digest(state,profile,recipient,now):
    """Use the same age, location, history and cadence rules for checks and sends."""
    p=state.profile(profile)
    last=p.get('digest_by_recipient',{}).get(recipient_key(recipient),p['last_digest'])
    due=now-last>=settings.DIGEST_MIN_HOURS*3600
    jobs=[]
    stale=0
    for original in state.pending(profile,recipient):
        if not within_window(original,now):
            stale+=1
            continue
        locs=matching_locations(original.get('locations',[]))
        if locs and (due or (settings.IMMEDIATE_HIGH_MATCH_ALERTS and original['score']>=settings.HIGH_MATCH_SCORE)):
            jobs.append(dict(original,locations=locs))
    return due,ranked(jobs),stale


def deliver_profile(state,profile,now,degraded=False,send=None,stats=None):
    sender,recipients,password=configuration(profile)
    p=state.profile(profile)
    stats={} if stats is None else stats
    stats.update(delivered=0,messages_accepted=0,recipients_refused=0,
                 recipients=len(recipients),eligible_by_recipient=[],stale_by_recipient=[])
    send=send or send_email
    # Keep the profile fallback unchanged during this pass. Only accepted
    # recipients get a new clock, so an earlier rejection is still due.
    digest_accepted=False
    for recipient in recipients:
        due,jobs,stale=pending_digest(state,profile,recipient,now)
        stats['eligible_by_recipient'].append(len(jobs))
        stats['stale_by_recipient'].append(stale)
        if not jobs and not (due and settings.EMAIL_WHEN_EMPTY):
            continue
        batch=jobs[:settings.MAX_EMAIL_JOBS]
        subject,body,text=build_email(profile,batch,len(jobs)-len(batch),degraded)
        try:
            send(sender,recipient,password,subject,body,text)
        except smtplib.SMTPRecipientsRefused:
            stats['recipients_refused']+=1
            continue
        stats['messages_accepted']+=1
        stats['delivered']+=len(batch)
        if due:
            p.setdefault('digest_by_recipient',{})[recipient_key(recipient)]=now
            digest_accepted=True
        state.delivered(profile,recipient,batch,now)
    if digest_accepted and not stats['recipients_refused']:
        p['last_digest']=now
    state.prune(profile,recipients,now,settings.STATE_RETENTION_DAYS)
    state.save()
    return stats['delivered']


def check_mail(state,profiles,now):
    """Authenticate and inspect the saved queue without sending or writing state."""
    mail=Gmail()
    try:
        configs={profile:configuration(profile) for profile in profiles}
        for profile,(sender,recipients,password) in configs.items():
            plans=[pending_digest(state,profile,r,now) for r in recipients]
            known={rid for sent in state.profile(profile)['sent'].values() for rid in sent}
            print(json.dumps({'profile':profile,'recipients':len(recipients),
                              'returning_recipients':sum(recipient_key(r) in known for r in recipients),
                              'eligible_by_recipient':[len(jobs) for _,jobs,_ in plans],
                              'next_batch_sizes':[min(len(jobs),settings.MAX_EMAIL_JOBS) for _,jobs,_ in plans],
                              'stale_by_recipient':[n for _,_,n in plans]}))
        mail.connect(sender,password)
        print('Gmail authenticated. No mail sent.')
        return 0
    except (MailError,ValueError) as exc:
        detail=str(exc) if isinstance(exc,MailError) else 'Check Gmail sender, app password and recipient settings'
        print('::error title=Mail check failed::'+detail)
        return 1
    finally:
        mail.close()


def deliver_all(state,profiles,now,summary):
    # The queue for both profiles is durable before the first SMTP attempt.
    state.save()
    errors=[]
    if state.data.get('mail_retry_after',0)>now and os.environ.get('GITHUB_EVENT_NAME')=='schedule':
        summary['mail_retry_after_utc']=time.strftime('%Y-%m-%d %H:%M UTC',time.gmtime(state.data['mail_retry_after']))
        errors.append('Gmail authentication is paused after a rejection. Check the sender and app password.')
        return errors
    state.data.pop('mail_retry_after',None)
    mail=Gmail()
    try:
        for profile in profiles:
            stats=summary['profiles'][profile]
            try:
                deliver_profile(state,profile,now,summary['degraded'],mail.send,stats)
            except MailError as exc:
                if exc.auth_rejected:
                    state.data['mail_retry_after']=now+settings.GMAIL_AUTH_RETRY_HOURS*3600
                    summary['mail_retry_after_utc']=time.strftime('%Y-%m-%d %H:%M UTC',time.gmtime(state.data['mail_retry_after']))
                errors.append(str(exc))
                break  # Same account and session for both profiles.
            except ValueError:
                errors.append(profile+' configuration or message is invalid. Check Gmail settings and recipients.')
                continue
            except Exception as exc:
                errors.append(profile+' delivery or checkpoint failed ('+type(exc).__name__+')')
                break
            if stats['recipients_refused']:
                errors.append(profile+' recipient refused. Check the recipient list.')
    finally:
        mail.close()
    state.save()
    return errors


def provider_counts(reports):
    counts={}
    for r in reports:
        provider=r['source'].split(':',1)[0]
        group=counts.setdefault(provider,{})
        status=r['status']
        group[status]=group.get(status,0)+1
        if status in ('deferred','failed'):
            reasons=group.setdefault('reasons',{})
            reason=r.get('error','unknown')
            reasons[reason]=reasons.get(reason,0)+1
    return counts


def main(default_profile=None):
    parser=argparse.ArgumentParser(description='Collect, rank and preview job alerts')
    parser.add_argument('--profile',choices=('tech','finance','all'),default=default_profile or 'all')
    parser.add_argument('--send',action='store_true',help='Send email; otherwise only write previews')
    parser.add_argument('--dry-run',action='store_true',help='Explicitly disable email delivery and AI calls')
    parser.add_argument('--queue-only',action='store_true',help='Collect and save new matches without sending')
    parser.add_argument('--check-mail',action='store_true',help='Check Gmail and saved queue without sending')
    parser.add_argument('--input',type=Path,help='Read normalized JSON fixtures instead of network sources')
    parser.add_argument('--output',type=Path,default=Path('output'))
    args=parser.parse_args()
    home=Path(os.environ.get('JOB_ALERT_HOME','state'))
    home.mkdir(parents=True,exist_ok=True)
    now=time.time()
    state=State(home)
    profiles=['tech','finance'] if args.profile=='all' else [args.profile]
    if args.check_mail:
        if args.send or args.dry_run or args.input or args.queue_only:
            parser.error('--check-mail must run separately from collection')
        return check_mail(state,profiles,now)
    if args.queue_only and (args.send or args.dry_run):
        parser.error('--queue-only must run separately from --send and --dry-run')
    send=args.send and not args.dry_run
    if args.input:
        raw=json.loads(args.input.read_text(encoding='utf-8'))
        reports=[{'source':'offline input','status':'ok','jobs':len(raw)}]
        metrics={}
    else:
        client=HttpClient(home/'cache',state.data['cooldowns'])
        collector=Collector(client,state,now)
        raw=collector.collect()
        reports=collector.reports
        metrics={'requests':client.requests,'cache_hits':client.hits,'retries':client.retries}
        client.prune()
    successful=sum(r['status']=='ok' for r in reports)
    failed=sum(r['status']=='failed' for r in reports)
    deferred=sum(r['status']=='deferred' for r in reports)
    ratio=failed/max(1,successful+failed)
    degraded=ratio>=settings.SOURCE_FAILURE_WARNING_RATIO or deferred>0
    unhealthy=successful==0 or ratio>=settings.SOURCE_FAILURE_ERROR_RATIO
    summary={'raw_jobs':len(raw),'sources_ok':successful,'sources_failed':failed,'sources_deferred':deferred,'ny_nj_only':settings.NY_NJ_ONLY,'degraded':degraded,'profiles':{},**metrics}
    merged=merge_jobs(raw)
    matches=match_profiles(merged,now)
    summary['shared_matches']=sum(len(j.get('matching_profiles',[]))>1 for j in matches['tech'])
    summary['providers']=provider_counts(reports)
    summary['dated_only']=os.environ.get('JOB_ALERTS_DATED_ONLY')=='true'
    summary['mode']='send' if send else 'queue' if args.queue_only else 'preview'
    summary['sources_unhealthy']=unhealthy
    args.output.mkdir(parents=True,exist_ok=True)
    for profile in profiles:
        jobs=ranked(matches[profile])
        if summary['dated_only']:
            jobs=[j for j in jobs if within_window(j,now)]
        if (send or args.queue_only) and settings.ENABLE_AI:
            uncertain=[j for j in jobs if j['confidence']=='review']
            verdicts=classify(uncertain,profile,state,now)
            rejected={uncertain[i]['url'] for i,value in verdicts.items() if value is False}
            jobs=[j for j in jobs if j['url'] not in rejected]
        summary['profiles'][profile]={'matches':len(jobs),'delivered':0,'messages_accepted':0}
        atomic_json(args.output/(profile+'_matches.json'),[{k:v for k,v in j.items() if k!='description'} for j in jobs])
        subject,body,text=build_email(profile,jobs[:settings.MAX_EMAIL_JOBS],max(0,len(jobs)-settings.MAX_EMAIL_JOBS),degraded)
        (args.output/(profile+'_preview.html')).write_text(body,encoding='utf-8')
        if send or args.queue_only:
            state.enqueue(profile,jobs,now)
    if args.queue_only:
        state.save()
        print('::warning::Delivery paused. Saved matches without contacting Gmail.')
    errors=deliver_all(state,profiles,now,summary) if send else []
    # Dry-run collection may warm disposable HTTP cache, but does not save
    # authoritative state, consume pending alerts, or mark anything delivered.
    summary['errors']=errors
    atomic_json(args.output/'health.json',{'summary':summary,'sources':reports})
    print(json.dumps(summary,indent=2))
    step_summary=os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary,'a',encoding='utf-8') as f:
            f.write('## Job alert health\n\n```json\n'+json.dumps(summary,indent=2)+'\n```\n')
            f.write('\n| Source | Status | Jobs | Detail |\n|---|---|---:|---|\n')
            for r in sorted(reports,key=lambda r:(r['status'],r['source'])):
                f.write('| '+r['source'].replace('|','/')+' | '+r['status']+' | '+str(r.get('jobs',0))+' | '+r.get('error',r.get('reason',''))+' |\n')
    if degraded:
        print('::warning::Job coverage is partial; inspect the source health summary.')
    for error in errors:
        print('::error title=Job alert delivery::'+error)
    if unhealthy:
        print('::error title=Job source coverage::Too many source failures. Check provider counts separately from email status.')
    return 1 if errors or unhealthy else 0


if __name__=='__main__':
    sys.exit(main())
