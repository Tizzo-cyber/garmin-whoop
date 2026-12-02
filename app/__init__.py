"""
Garmin WHOOP - Flask App with AI Coaches
Version: 2.8.1 - Pace with negative values for improvement - 2024-12-07
"""

from flask import Flask, jsonify, request, send_from_directory, Response, stream_with_context
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, date, timedelta
from functools import wraps
from sqlalchemy import or_
import jwt
import os

import json
import math
import requests

from config import Config
from app.models import RelaxSession, WeightEntry, db, User, DailyMetric, Activity, SyncLog, ChatMessage, UserMemory, FatigueLog, WeeklyCheck, FoodEntry, GymProfile, WorkoutProgram, WorkoutDay, ProgramExercise, ExerciseLog, WorkoutSession, GymWeeklyReport
from app.exercises import EXERCISES, get_exercises_for_ui, get_exercise_by_id, select_exercises_for_day, get_exercises_for_muscle
from app.garmin_sync import GarminSyncService


def create_app():
    app = Flask(__name__, static_folder='../static', static_url_path='')
    app.config.from_object(Config)
    
    # Init extensions
    db.init_app(app)
    CORS(app)
    
    # Create tables
    with app.app_context():
        db.create_all()
        
        # Auto-migration: aggiungi nuove colonne se non esistono
        try:
            from sqlalchemy import text
            migrations = [
                "ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS fitness_age INTEGER",
                "ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS race_time_5k INTEGER",
                "ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS race_time_10k INTEGER",
                "ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS race_time_half INTEGER",
                "ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS race_time_marathon INTEGER",
                # User nutrition goals
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS calorie_goal INTEGER DEFAULT 2000",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS protein_goal INTEGER DEFAULT 120",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS carbs_goal INTEGER DEFAULT 250",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS fat_goal INTEGER DEFAULT 70",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS diet VARCHAR(20) DEFAULT 'omnivore'",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS food_restrictions TEXT",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS height_cm INTEGER",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS sex VARCHAR(1)",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS weight_goal_kg FLOAT",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS goal_date DATE",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS goal_rate FLOAT",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS auto_plan BOOLEAN DEFAULT TRUE",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS goal_start_kg FLOAT",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS goal_start_date DATE",
                # Cycle tracking (Dr. Stacy Sims)
                "ALTER TABLE gym_profiles ADD COLUMN IF NOT EXISTS track_cycle BOOLEAN DEFAULT FALSE",
                "ALTER TABLE gym_profiles ADD COLUMN IF NOT EXISTS cycle_length INTEGER DEFAULT 28",
                "ALTER TABLE gym_profiles ADD COLUMN IF NOT EXISTS last_period_start DATE",
                # Periodization
                "ALTER TABLE gym_profiles ADD COLUMN IF NOT EXISTS periodization_type VARCHAR(20) DEFAULT 'simple'",
                # Favorite exercises
                "ALTER TABLE gym_profiles ADD COLUMN IF NOT EXISTS favorite_exercises TEXT DEFAULT '[]'",
                "ALTER TABLE gym_profiles ADD COLUMN IF NOT EXISTS custom_exercises TEXT DEFAULT '[]'",
                # DUP tracking for exercise logs
                "ALTER TABLE exercise_logs ADD COLUMN IF NOT EXISTS day_type VARCHAR(20)",
                "ALTER TABLE exercise_logs ADD COLUMN IF NOT EXISTS target_reps INTEGER",
                "ALTER TABLE exercise_logs ADD COLUMN IF NOT EXISTS target_rpe INTEGER",
                "ALTER TABLE exercise_logs ADD COLUMN IF NOT EXISTS completed_target BOOLEAN DEFAULT FALSE",
            ]
            for sql in migrations:
                try:
                    db.session.execute(text(sql))
                    db.session.commit()
                except Exception as e:
                    db.session.rollback()
                    print(f"[Migration] {sql[:50]}... -> {e}")
            print("[OK] Auto-migration completata")
        except Exception as e:
            print(f"[WARN] Auto-migration warning: {e}")
    
    # ========== AUTH HELPERS ==========
    
    def token_required(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            token = request.headers.get('Authorization', '').replace('Bearer ', '')
            if not token:
                return jsonify({'error': 'Token mancante'}), 401
            try:
                data = jwt.decode(token, app.config['SECRET_KEY'], algorithms=['HS256'])
                current_user = User.query.get(data['user_id'])
                if not current_user:
                    return jsonify({'error': 'Utente non trovato'}), 401
            except jwt.ExpiredSignatureError:
                return jsonify({'error': 'Token scaduto'}), 401
            except:
                return jsonify({'error': 'Token non valido'}), 401
            return f(current_user, *args, **kwargs)
        return decorated
    
    # ========== AUTH ROUTES ==========
    
    @app.route('/api/register', methods=['POST'])
    def register():
        """Registra un nuovo utente"""
        data = request.get_json()
        
        if not data.get('email') or not data.get('password'):
            return jsonify({'error': 'Email e password richiesti'}), 400
        
        if User.query.filter_by(email=data['email']).first():
            return jsonify({'error': 'Email già registrata'}), 400
        
        user = User(
            email=data['email'],
            password_hash=generate_password_hash(data['password']),
            name=data.get('name'),
            birth_year=data.get('birth_year')
        )
        
        # Se fornite, salva anche credenziali Garmin
        if data.get('garmin_email') and data.get('garmin_password'):
            user.garmin_email = data['garmin_email']
            user.set_garmin_password(data['garmin_password'], app.config['ENCRYPTION_KEY'])
        
        db.session.add(user)
        db.session.commit()
        
        return jsonify({'message': 'Utente creato', 'user_id': user.id}), 201
    
    @app.route('/api/login', methods=['POST'])
    def login():
        """Login e ottieni token JWT"""
        data = request.get_json()
        
        user = User.query.filter_by(email=data.get('email')).first()
        if not user or not check_password_hash(user.password_hash, data.get('password', '')):
            return jsonify({'error': 'Credenziali non valide'}), 401
        
        token = jwt.encode({
            'user_id': user.id,
            'exp': datetime.utcnow() + timedelta(days=30)
        }, app.config['SECRET_KEY'], algorithm='HS256')
        
        return jsonify({
            'token': token,
            'user': {
                'id': user.id,
                'email': user.email,
                'name': user.name,
                'birth_year': user.birth_year,
                'garmin_connected': bool(user.garmin_email),
                'diet': user.diet or 'omnivore',
                'food_restrictions': user.food_restrictions or '',
                'last_sync': user.last_sync.isoformat() if user.last_sync else None
            }
        })
    
    # ========== RESET PASSWORD ==========

    _reset_calls = {}

    def _send_mail(to, subject, html, text, idem=None):
        """Invia una email: Resend (RESEND_API_KEY) oppure SMTP (SMTP_HOST). Ritorna True se inviata."""
        sender = os.environ.get('MAIL_FROM', 'SENSEI <onboarding@resend.dev>')
        key = os.environ.get('RESEND_API_KEY')
        try:
            if key:
                import time as _t
                hdr = {'Authorization': 'Bearer ' + key}
                if idem:
                    hdr['Idempotency-Key'] = idem
                for attempt in range(3):
                    try:
                        r = requests.post('https://api.resend.com/emails', headers=hdr,
                                          json={'from': sender, 'to': [to], 'subject': subject, 'html': html, 'text': text}, timeout=15)
                    except requests.RequestException as e:
                        print('[MAIL] rete:', e)
                        _t.sleep(1 + attempt)
                        continue
                    if r.status_code < 300:
                        return True
                    print('[MAIL] Resend errore', r.status_code, r.text[:200])
                    if r.status_code == 429 or r.status_code >= 500:
                        _t.sleep(min(float(r.headers.get('retry-after', 1 + attempt)), 5))
                        continue
                    return False
                return False
            host = os.environ.get('SMTP_HOST')
            if host:
                import smtplib
                from email.message import EmailMessage
                msg = EmailMessage()
                msg['From'] = os.environ.get('SMTP_FROM') or os.environ.get('SMTP_USER') or sender
                msg['To'] = to
                msg['Subject'] = subject
                msg.set_content(text)
                msg.add_alternative(html, subtype='html')
                with smtplib.SMTP(host, int(os.environ.get('SMTP_PORT', '587')), timeout=15) as s:
                    s.starttls()
                    if os.environ.get('SMTP_USER'):
                        s.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASSWORD', ''))
                    s.send_message(msg)
                return True
        except Exception as e:
            print('[MAIL] errore invio:', e)
        return False

    def _mail_configured():
        return bool(os.environ.get('RESEND_API_KEY') or os.environ.get('SMTP_HOST'))

    def _reset_fp(user):
        import hashlib
        return hashlib.sha256((user.password_hash or '').encode()).hexdigest()[:12]

    @app.route('/api/password/forgot', methods=['POST'])
    def password_forgot():
        """Invia un link per reimpostare la password. Risposta sempre uguale: non rivela se l'email esiste."""
        data = request.get_json(silent=True) or {}
        email = str(data.get('email') or '').strip()
        if not email:
            return jsonify({'error': 'Inserisci la tua email'}), 400
        if not _mail_configured():
            return jsonify({'error': "L'invio email non e' ancora configurato sul server."}), 501
        import time
        now = time.time()
        calls = [x for x in _reset_calls.get(email.lower(), []) if now - x < 3600]
        if len(calls) >= 3:
            return jsonify({'message': 'Se l\'email esiste, ti abbiamo inviato un link.'})
        calls.append(now)
        _reset_calls[email.lower()] = calls
        user = User.query.filter(db.func.lower(User.email) == email.lower()).first()
        if user:
            tok = jwt.encode({'user_id': user.id, 'purpose': 'reset', 'fp': _reset_fp(user),
                              'exp': datetime.utcnow() + timedelta(minutes=30)}, app.config['SECRET_KEY'], algorithm='HS256')
            base = (os.environ.get('APP_URL') or request.host_url).rstrip('/')
            link = f"{base}/?reset={tok}"
            text = f"Ciao,\nper scegliere una nuova password SENSEI apri questo link (vale 30 minuti):\n{link}\n\nSe non l'hai chiesto tu, ignora questa email."
            html = (f"<p>Ciao,</p><p>per scegliere una nuova password SENSEI clicca qui (il link vale 30 minuti):</p>"
                    f"<p><a href=\"{link}\" style=\"background:#C6FF1A;color:#0B0D10;padding:12px 18px;border-radius:10px;text-decoration:none;font-weight:700\">Scegli nuova password</a></p>"
                    f"<p style=\"color:#666;font-size:13px\">Se non l'hai chiesto tu, ignora questa email.</p>")
            ok_mail = _send_mail(user.email, 'SENSEI: reimposta la password', html, text, idem=f'pwreset-{user.id}-{tok[-24:]}')
            print(f'[RESET] utente {user.id} trovato, invio email: {"OK" if ok_mail else "FALLITO"}')
        else:
            print('[RESET] nessun utente con questa email')
        return jsonify({'message': 'Se l\'email esiste, ti abbiamo inviato un link.'})

    @app.route('/api/password/reset', methods=['POST'])
    def password_reset():
        data = request.get_json(silent=True) or {}
        pw = str(data.get('password') or '')
        if len(pw) < 8:
            return jsonify({'error': 'La password deve avere almeno 8 caratteri'}), 400
        try:
            d = jwt.decode(str(data.get('token') or ''), app.config['SECRET_KEY'], algorithms=['HS256'])
            if d.get('purpose') != 'reset':
                raise ValueError('purpose')
            user = User.query.get(d['user_id'])
            if not user or d.get('fp') != _reset_fp(user):
                raise ValueError('used')
        except jwt.ExpiredSignatureError:
            return jsonify({'error': 'Il link e\' scaduto: richiedine uno nuovo.'}), 400
        except Exception:
            return jsonify({'error': 'Link non valido o gia\' usato: richiedine uno nuovo.'}), 400
        user.password_hash = generate_password_hash(pw)
        db.session.commit()
        return jsonify({'message': 'Password aggiornata: ora puoi accedere.'})

    @app.route('/api/password/change', methods=['POST'])
    @token_required
    def password_change(current_user):
        data = request.get_json(silent=True) or {}
        if not check_password_hash(current_user.password_hash, str(data.get('current') or '')):
            return jsonify({'error': 'La password attuale non e\' corretta'}), 400
        pw = str(data.get('password') or '')
        if len(pw) < 8:
            return jsonify({'error': 'La nuova password deve avere almeno 8 caratteri'}), 400
        current_user.password_hash = generate_password_hash(pw)
        db.session.commit()
        return jsonify({'message': 'Password cambiata'})

    @app.route('/api/profile', methods=['GET', 'PUT'])
    @token_required
    def update_profile(current_user):
        """Legge o aggiorna il profilo utente"""
        if request.method == 'GET':
            return jsonify({'name': current_user.name, 'birth_year': current_user.birth_year, 'height_cm': current_user.height_cm, 'sex': current_user.sex,
                            'diet': current_user.diet or 'omnivore', 'food_restrictions': current_user.food_restrictions or ''})
        data = request.get_json() or {}
        try:
            h_in = int(data.get('height_cm')) if data.get('height_cm') not in (None, '') else None
        except (TypeError, ValueError):
            h_in = None
        if h_in and 120 <= h_in <= 230:
            current_user.height_cm = h_in
        if data.get('sex') in ('m', 'f'):
            current_user.sex = data['sex']
        if data.get('diet') in ('omnivore', 'pescatarian', 'vegetarian', 'vegan'):
            current_user.diet = data['diet']
        if 'food_restrictions' in data:
            current_user.food_restrictions = str(data.get('food_restrictions') or '').strip()[:300]
        if data.get('name'):
            current_user.name = data['name']
        if data.get('birth_year'):
            current_user.birth_year = data['birth_year']
        if data.get('sport_goals'):
            current_user.sport_goals = data['sport_goals']
        db.session.commit()
        return jsonify({'message': 'Profilo aggiornato'})
    
    # ========== GARMIN CONFIG ==========
    
    @app.route('/api/garmin/connect', methods=['POST'])
    @token_required
    def connect_garmin(current_user):
        """Collega account Garmin"""
        data = request.get_json()
        
        if not data.get('garmin_email') or not data.get('garmin_password'):
            return jsonify({'error': 'Credenziali Garmin richieste'}), 400
        
        # Verifica credenziali
        try:
            from garminconnect import Garmin
            client = Garmin(data['garmin_email'], data['garmin_password'])
            client.login()
        except Exception as e:
            return jsonify({'error': f'Login Garmin fallito: {str(e)}'}), 400
        
        # Salva credenziali
        current_user.garmin_email = data['garmin_email']
        current_user.set_garmin_password(data['garmin_password'], app.config['ENCRYPTION_KEY'])
        db.session.commit()
        
        return jsonify({'message': 'Account Garmin collegato'})
    
    @app.route('/api/garmin/disconnect', methods=['POST'])
    @token_required
    def disconnect_garmin(current_user):
        """Scollega account Garmin"""
        current_user.garmin_email = None
        current_user.garmin_password_encrypted = None
        db.session.commit()
        return jsonify({'message': 'Account Garmin scollegato'})
    
    # ========== SYNC ==========
    
    @app.route('/api/sync', methods=['POST'])
    @token_required
    def sync_now(current_user):
        """Sincronizza dati Garmin ora"""
        if not current_user.garmin_email:
            return jsonify({'error': 'Account Garmin non collegato'}), 400
        
        data = request.get_json() or {}
        days_back = data.get('days_back', 7)
        offset_days = data.get('offset_days', 0)  # Per sync a blocchi
        
        service = GarminSyncService(app.config['ENCRYPTION_KEY'])
        result = service.sync_user(current_user, days_back=days_back, offset_days=offset_days)
        
        return jsonify(result)
    
    _year_sync_state = {}  # user_id -> stato avanzamento (in memoria)
    
    @app.route('/api/sync/year/status', methods=['GET'])
    @token_required
    def sync_year_status(current_user):
        """Avanzamento del sync annuale"""
        return jsonify(_year_sync_state.get(current_user.id, {'status': 'idle'}))
    
    @app.route('/api/sync/year', methods=['POST'])
    @token_required
    def sync_year(current_user):
        """Sincronizza l'ultimo anno da Garmin a blocchi di 30 giorni, in background"""
        if not current_user.garmin_email:
            return jsonify({'error': 'Account Garmin non collegato'}), 400
        st = _year_sync_state.get(current_user.id)
        if st and st.get('status') == 'running':
            return jsonify({'message': 'Sync anno già in corso', 'status': st})
        
        user_id = current_user.id
        total = 12
        state = {'status': 'running', 'block': 0, 'total': total, 'metrics': 0, 'activities': 0,
                 'errors': [], 'message': 'Login a Garmin...'}
        _year_sync_state[user_id] = state
        
        def run():
            import time
            try:
                with app.app_context():
                    from garminconnect import Garmin
                    user = User.query.get(user_id)
                    service = GarminSyncService(app.config['ENCRYPTION_KEY'])
                    # Un solo login per tutti i blocchi (meno rischio di blocco da Garmin)
                    pw = user.get_garmin_password(app.config['ENCRYPTION_KEY'])
                    client = Garmin(user.garmin_email, pw)
                    client.login()
                    since = date.today() - timedelta(days=total * 30)
                    for block in range(total):
                        state['block'] = block + 1
                        state['message'] = f'Blocco {block + 1} di {total}...'
                        result = service.sync_user(
                            user, days_back=30, offset_days=block * 30, client=client,
                            activities_since=since if block == 0 else None)
                        state['metrics'] += result.get('metrics_synced', 0)
                        state['activities'] += result.get('activities_synced', 0)
                        state['errors'].extend(result.get('errors', [])[:3])
                        state['errors'] = state['errors'][-5:]
                        if not result.get('success'):
                            state['status'] = 'error'
                            state['message'] = 'Sync interrotto: ' + (result['errors'][0] if result.get('errors') else 'errore')
                            return
                        time.sleep(3)  # pausa per non farsi bloccare da Garmin
                    state['status'] = 'done'
                    state['message'] = f"Completato: {state['metrics']} giorni, {state['activities']} attività"
            except Exception as e:
                import traceback
                traceback.print_exc()
                state['status'] = 'error'
                state['message'] = 'Login/sync Garmin fallito: ' + str(e)
        
        import threading
        threading.Thread(target=run, daemon=True).start()
        return jsonify({'message': 'Sync anno avviata', 'status': state})
    
    # ========== METRICS ==========
    
    @app.route('/api/metrics/today', methods=['GET'])
    @token_required
    def get_today_metrics(current_user):
        """Ottieni metriche di oggi"""
        metric = DailyMetric.query.filter_by(
            user_id=current_user.id,
            date=date.today()
        ).first()
        
        if not metric:
            return jsonify({'message': 'Nessun dato per oggi. Esegui sync.'}), 404
        
        return jsonify(_metric_to_dict(metric))
    
    @app.route('/api/metrics/range', methods=['GET'])
    @token_required
    def get_metrics_range(current_user):
        """Ottieni metriche per un range di date"""
        start = request.args.get('start', (date.today() - timedelta(days=7)).isoformat())
        end = request.args.get('end', date.today().isoformat())
        
        metrics = DailyMetric.query.filter(
            DailyMetric.user_id == current_user.id,
            DailyMetric.date >= start,
            DailyMetric.date <= end
        ).order_by(DailyMetric.date.desc()).all()
        
        return jsonify([_metric_to_dict(m) for m in metrics])
    
    @app.route('/api/metrics/summary', methods=['GET'])
    @token_required
    def get_summary(current_user):
        """Ottieni summary con tutti i dati"""
        days = request.args.get('days', 30, type=int)
        start_date = date.today() - timedelta(days=days)
        
        metrics = DailyMetric.query.filter(
            DailyMetric.user_id == current_user.id,
            DailyMetric.date >= start_date
        ).order_by(DailyMetric.date.desc()).all()
        
        if not metrics:
            return jsonify({'message': 'Nessun dato disponibile'}), 404
        
        def safe_avg(lst):
            vals = [x for x in lst if x is not None]
            return round(sum(vals) / len(vals), 1) if vals else None
        
        return jsonify({
            'period': {
                'start': start_date.isoformat(),
                'end': date.today().isoformat(),
                'days_with_data': len(metrics)
            },
            'averages': {
                'recovery': safe_avg([m.recovery_score for m in metrics]),
                'strain': safe_avg([m.strain_score for m in metrics]),
                'sleep_performance': safe_avg([m.sleep_performance for m in metrics]),
                'sleep_hours': safe_avg([m.sleep_seconds / 3600 if m.sleep_seconds else None for m in metrics]),
                'biological_age': safe_avg([m.biological_age for m in metrics]),
                'resting_hr': safe_avg([m.resting_hr for m in metrics]),
                'vo2_max': safe_avg([m.vo2_max for m in metrics]),
                'steps': safe_avg([m.steps for m in metrics]),
                'stress_avg': safe_avg([m.stress_avg for m in metrics]),
                'hrv': safe_avg([m.hrv_last_night for m in metrics]),
                'body_battery_high': safe_avg([m.body_battery_high for m in metrics]),
                'body_battery_low': safe_avg([m.body_battery_low for m in metrics]),
                'bio_impacts': {
                    'rhr': safe_avg([m.bio_age_rhr_impact for m in metrics]),
                    'vo2': safe_avg([m.bio_age_vo2_impact for m in metrics]),
                    'sleep': safe_avg([m.bio_age_sleep_impact for m in metrics]),
                    'steps': safe_avg([m.bio_age_steps_impact for m in metrics]),
                    'stress': safe_avg([m.bio_age_stress_impact for m in metrics]),
                    'hrz': safe_avg([m.bio_age_hrz_impact for m in metrics]),
                }
            },
            'real_age': current_user.get_real_age(),
            'today': _metric_to_dict(metrics[0]) if metrics else None
        })
    
    @app.route('/api/metrics/trend', methods=['GET'])
    @token_required
    def get_trend(current_user):
        """Ottieni trend età biologica e altre metriche"""
        days = request.args.get('days', 90, type=int)
        start_date = date.today() - timedelta(days=days)
        
        metrics = DailyMetric.query.filter(
            DailyMetric.user_id == current_user.id,
            DailyMetric.date >= start_date
        ).order_by(DailyMetric.date.asc()).all()
        
        trend_data = [{
            'date': m.date.isoformat(),
            'biological_age': m.biological_age,
            'recovery': m.recovery_score,
            'strain': m.strain_score,
            'sleep_hours': round(m.sleep_seconds / 3600, 1) if m.sleep_seconds else None,
            'stress': m.stress_avg,
            'hrv': m.hrv_last_night,
            'rhr': m.resting_hr,
            'body_battery_high': m.body_battery_high,
            'body_battery_low': m.body_battery_low,
            'steps': m.steps,
            'vo2_max': m.vo2_max,
        } for m in metrics]
        
        # Calculate pace of aging
        pace = None
        if len(metrics) >= 30:
            recent = [m.biological_age for m in metrics[-15:] if m.biological_age]
            older = [m.biological_age for m in metrics[:15] if m.biological_age]
            if recent and older:
                pace = round((sum(recent)/len(recent) - sum(older)/len(older)) * 12, 1)
        
        return jsonify({
            'data': trend_data,
            'real_age': current_user.get_real_age(),
            'pace_of_aging': pace
        })
    
    # ========== INTRADAY DATA ==========
    
    @app.route('/api/intraday/body-battery', methods=['GET'])
    @token_required
    def get_body_battery_intraday(current_user):
        """Ottieni dati intraday Body Battery"""
        from garminconnect import Garmin
        
        day = request.args.get('date', date.today().isoformat())
        
        if not current_user.garmin_email or not current_user.garmin_password_encrypted:
            return jsonify({'error': 'Garmin non connesso'}), 400
        
        try:
            # Decrypt e connetti
            from cryptography.fernet import Fernet
            fernet = Fernet(app.config['ENCRYPTION_KEY'])
            password = fernet.decrypt(current_user.garmin_password_encrypted.encode()).decode()
            
            client = Garmin(current_user.garmin_email, password)
            client.login()
            
            # Ottieni dati body battery
            bb_data = client.get_body_battery(day)
            
            if not bb_data:
                return jsonify({'data': [], 'date': day})
            
            # Estrai i datapoint
            datapoints = []
            if isinstance(bb_data, list):
                for item in bb_data:
                    if 'bodyBatteryValuesArray' in item:
                        for val in item['bodyBatteryValuesArray']:
                            if val and len(val) >= 2:
                                ts = val[0]  # timestamp in ms
                                value = val[1]  # body battery value
                                if value is not None:
                                    datapoints.append({
                                        'timestamp': ts,
                                        'time': datetime.fromtimestamp(ts/1000).strftime('%H:%M'),
                                        'value': value
                                    })
            elif isinstance(bb_data, dict):
                if 'bodyBatteryValuesArray' in bb_data:
                    for val in bb_data['bodyBatteryValuesArray']:
                        if val and len(val) >= 2:
                            ts = val[0]
                            value = val[1]
                            if value is not None:
                                datapoints.append({
                                    'timestamp': ts,
                                    'time': datetime.fromtimestamp(ts/1000).strftime('%H:%M'),
                                    'value': value
                                })
            
            # Ordina per timestamp
            datapoints.sort(key=lambda x: x['timestamp'])
            
            return jsonify({
                'data': datapoints,
                'date': day,
                'min': min([d['value'] for d in datapoints]) if datapoints else None,
                'max': max([d['value'] for d in datapoints]) if datapoints else None
            })
            
        except Exception as e:
            return jsonify({'error': str(e), 'data': []}), 500
    
    @app.route('/api/intraday/stress', methods=['GET'])
    @token_required  
    def get_stress_intraday(current_user):
        """Ottieni dati intraday Stress"""
        from garminconnect import Garmin
        
        day = request.args.get('date', date.today().isoformat())
        
        if not current_user.garmin_email or not current_user.garmin_password_encrypted:
            return jsonify({'error': 'Garmin non connesso'}), 400
        
        try:
            from cryptography.fernet import Fernet
            fernet = Fernet(app.config['ENCRYPTION_KEY'])
            password = fernet.decrypt(current_user.garmin_password_encrypted.encode()).decode()
            
            client = Garmin(current_user.garmin_email, password)
            client.login()
            
            stress_data = client.get_stress_data(day)
            
            datapoints = []
            if stress_data and 'stressValuesArray' in stress_data:
                for val in stress_data['stressValuesArray']:
                    if val and len(val) >= 2:
                        ts = val[0]
                        value = val[1]
                        if value is not None and value >= 0:  # -1 = no data
                            datapoints.append({
                                'timestamp': ts,
                                'time': datetime.fromtimestamp(ts/1000).strftime('%H:%M'),
                                'value': value
                            })
            
            datapoints.sort(key=lambda x: x['timestamp'])
            
            return jsonify({
                'data': datapoints,
                'date': day,
                'avg': round(sum(d['value'] for d in datapoints) / len(datapoints)) if datapoints else None
            })
            
        except Exception as e:
            return jsonify({'error': str(e), 'data': []}), 500
    
    # ========== ACTIVITIES ==========
    
    @app.route('/api/activities', methods=['GET'])
    @token_required
    def get_activities(current_user):
        """Ottieni lista attività"""
        days = request.args.get('days', 7, type=int)
        limit = request.args.get('limit', 50, type=int)
        since = datetime.utcnow() - timedelta(days=days)
        
        activities = Activity.query.filter(
            Activity.user_id == current_user.id,
            Activity.start_time >= since
        ).order_by(Activity.start_time.desc()).limit(limit).all()
        
        return jsonify([{
            'id': a.id,
            'garmin_id': a.garmin_activity_id,
            'activity_name': a.activity_name,
            'activity_type': a.activity_type,
            'start_time': a.start_time.isoformat() if a.start_time else None,
            'duration_seconds': a.duration_seconds,
            'distance_meters': a.distance_meters,
            'calories': a.calories,
            'avg_hr': a.avg_hr,
            'max_hr': a.max_hr,
            'strain_score': a.strain_score,
            'aerobic_effect': a.aerobic_effect,
            'anaerobic_effect': a.anaerobic_effect
        } for a in activities])
    
    # ========== HEALTH CHECK ==========
    
    @app.route('/api/health', methods=['GET'])
    def health_check():
        """Health check per Railway"""
        return jsonify({
            'status': 'ok',
            'timestamp': datetime.utcnow().isoformat()
        })
    
    @app.route('/api/metrics/period', methods=['GET'])
    @token_required
    def get_period_metrics(current_user):
        """Ottieni metriche per periodo: day, week, month, year + 3 precedenti"""
        period_type = request.args.get('type', 'week')
        offset = request.args.get('offset', 0, type=int)
        
        today = date.today()
        
        def get_period_range(ptype, off):
            """Calcola range date per un periodo"""
            if ptype == 'day':
                target_date = today + timedelta(days=off)
                return target_date, target_date, target_date.strftime('%d %b')
            elif ptype == 'week':
                start_of_week = today - timedelta(days=today.weekday())
                start_date = start_of_week + timedelta(weeks=off)
                end_date = start_date + timedelta(days=6)
                return start_date, end_date, f"{start_date.strftime('%d %b')} - {end_date.strftime('%d %b')}"
            elif ptype == 'month':
                target_month = today.month + off
                target_year = today.year
                while target_month < 1:
                    target_month += 12
                    target_year -= 1
                while target_month > 12:
                    target_month -= 12
                    target_year += 1
                start_date = date(target_year, target_month, 1)
                if target_month == 12:
                    end_date = date(target_year + 1, 1, 1) - timedelta(days=1)
                else:
                    end_date = date(target_year, target_month + 1, 1) - timedelta(days=1)
                return start_date, end_date, start_date.strftime('%B %Y')
            else:  # year
                target_year = today.year + off
                return date(target_year, 1, 1), date(target_year, 12, 31), str(target_year)
        
        def calc_metrics(start_date, end_date):
            """Calcola metriche per un range di date"""
            metrics = DailyMetric.query.filter(
                DailyMetric.user_id == current_user.id,
                DailyMetric.date >= start_date,
                DailyMetric.date <= end_date
            ).all()
            
            activities = Activity.query.filter(
                Activity.user_id == current_user.id,
                Activity.start_time >= datetime.combine(start_date, datetime.min.time()),
                Activity.start_time <= datetime.combine(end_date, datetime.max.time())
            ).all()
            
            def avg(lst):
                vals = [x for x in lst if x is not None]
                return round(sum(vals)/len(vals), 1) if vals else None
            
            def total(lst):
                vals = [x for x in lst if x is not None]
                return sum(vals) if vals else 0
            
            return {
                'days_with_data': len(metrics),
                'rhr': avg([m.resting_hr for m in metrics]),
                'hrv': avg([m.hrv_last_night for m in metrics]),
                'sleep_hours': avg([m.sleep_seconds/3600 if m.sleep_seconds else None for m in metrics]),
                'sleep_score': avg([m.sleep_score for m in metrics]),
                'deep_sleep_min': avg([m.deep_sleep_seconds/60 if m.deep_sleep_seconds else None for m in metrics]),
                'rem_sleep_min': avg([m.rem_sleep_seconds/60 if m.rem_sleep_seconds else None for m in metrics]),
                'stress_avg': avg([m.stress_avg for m in metrics]),
                'steps_avg': avg([m.steps for m in metrics]),
                'steps_total': total([m.steps for m in metrics]),
                'calories_total': total([m.total_calories for m in metrics]),
                'active_calories': total([m.active_calories for m in metrics]),
                'distance_km': round(total([m.distance_meters for m in metrics]) / 1000, 1) if metrics else 0,
                'floors': total([m.floors_ascended for m in metrics]),
                'moderate_min': total([m.moderate_intensity_minutes for m in metrics]),
                'vigorous_min': total([m.vigorous_intensity_minutes for m in metrics]),
                'body_battery_high': avg([m.body_battery_high for m in metrics]),
                'body_battery_low': avg([m.body_battery_low for m in metrics]),
                'recovery': avg([m.recovery_score for m in metrics]),
                'strain': avg([m.strain_score for m in metrics]),
                'spo2': avg([m.avg_spo2 for m in metrics]),
                'activity_count': len(activities),
                'activity_duration_min': round(sum([a.duration_seconds/60 for a in activities if a.duration_seconds])),
                'activity_calories': sum([a.calories for a in activities if a.calories]),
            }
        
        # Periodo corrente
        start_date, end_date, label = get_period_range(period_type, offset)
        current_metrics = calc_metrics(start_date, end_date)
        
        # 3 periodi precedenti per confronto
        previous = []
        for i in range(1, 4):
            prev_start, prev_end, prev_label = get_period_range(period_type, offset - i)
            prev_metrics = calc_metrics(prev_start, prev_end)
            previous.append({
                'label': prev_label,
                'start': prev_start.isoformat(),
                'end': prev_end.isoformat(),
                'metrics': prev_metrics
            })
        
        # Dati giornalieri per il periodo corrente
        daily_metrics = DailyMetric.query.filter(
            DailyMetric.user_id == current_user.id,
            DailyMetric.date >= start_date,
            DailyMetric.date <= end_date
        ).order_by(DailyMetric.date.asc()).all()
        
        # Attività del periodo corrente
        activities = Activity.query.filter(
            Activity.user_id == current_user.id,
            Activity.start_time >= datetime.combine(start_date, datetime.min.time()),
            Activity.start_time <= datetime.combine(end_date, datetime.max.time())
        ).order_by(Activity.start_time.desc()).all()
        
        data = {
            'period': {
                'type': period_type,
                'label': label,
                'start': start_date.isoformat(),
                'end': end_date.isoformat(),
                'days_total': (end_date - start_date).days + 1,
                'days_with_data': current_metrics['days_with_data']
            },
            'current_time': _local_now().strftime('%H:%M'),
            'current_hour': _local_now().hour,
            'metrics': current_metrics,
            'previous': previous,
            'daily': [{
                'date': m.date.isoformat(),
                'day': m.date.strftime('%a'),
                'steps': m.steps,
                'calories': m.total_calories,
                'sleep_hours': round(m.sleep_seconds/3600, 1) if m.sleep_seconds else None,
                'stress': m.stress_avg,
                'rhr': m.resting_hr,
                'recovery': m.recovery_score,
                'strain': m.strain_score,
                'body_battery_high': m.body_battery_high,
            } for m in daily_metrics],
            'activities': [{
                'name': a.activity_name or a.activity_type,
                'type': a.activity_type,
                'date': a.start_time.strftime('%d/%m %H:%M') if a.start_time else None,
                'duration_min': round(a.duration_seconds / 60) if a.duration_seconds else None,
                'distance_km': round(a.distance_meters / 1000, 2) if a.distance_meters else None,
                'calories': a.calories,
            } for a in activities[:10]],
            'activity_count': len(activities)
        }
        
        return jsonify(data)
    
    @app.route('/api/metrics/healthspan', methods=['GET'])
    @token_required
    def get_healthspan_age(current_user):
        """Calcola Healthspan su 6 mesi di dati - FORMULA NORMALIZZATA"""
        import statistics
        
        today = date.today()
        six_months_ago = today - timedelta(days=180)
        
        metrics = DailyMetric.query.filter(
            DailyMetric.user_id == current_user.id,
            DailyMetric.date >= six_months_ago
        ).order_by(DailyMetric.date.desc()).all()
        
        activities = Activity.query.filter(
            Activity.user_id == current_user.id,
            Activity.start_time >= datetime.combine(six_months_ago, datetime.min.time())
        ).all()
        
        if len(metrics) < 30:
            return jsonify({'error': 'Servono almeno 30 giorni di dati', 'days': len(metrics)}), 400
        
        real_age = current_user.get_real_age()
        
        def avg(lst):
            vals = [x for x in lst if x is not None]
            return sum(vals)/len(vals) if vals else None
        
        def stdev(lst):
            vals = [x for x in lst if x is not None]
            return statistics.stdev(vals) if len(vals) >= 2 else 0
        
        # ═══ CALCOLO METRICHE NORMALIZZATE ═══
        # Ogni metrica dà un impatto da -1 a +1
        # Poi normalizziamo per chi ha meno dati
        
        impacts = {}
        raw_impacts = {}  # Per il calcolo normalizzato
        MAX_YEARS = 8  # Range finale ±8 anni
        
        # 1. DURATA SONNO
        sleep_hours = [m.sleep_seconds/3600 for m in metrics if m.sleep_seconds]
        avg_sleep = avg(sleep_hours)
        if avg_sleep:
            if 7 <= avg_sleep <= 8.5:
                raw_impacts['sleep_duration'] = -0.4  # Premio per sonno ottimale
                impacts['sleep_duration'] = {'value': round(avg_sleep, 1), 'impact': 0, 'unit': 'h', 'status': '🟢'}
            elif avg_sleep >= 6 or avg_sleep <= 9.5:
                raw = min(0.3, abs(avg_sleep - 7.5) * 0.2)
                raw_impacts['sleep_duration'] = raw
                impacts['sleep_duration'] = {'value': round(avg_sleep, 1), 'impact': 0, 'unit': 'h', 'status': '🟡'}
            else:
                raw = min(0.5, abs(avg_sleep - 7.5) * 0.25)
                raw_impacts['sleep_duration'] = raw
                impacts['sleep_duration'] = {'value': round(avg_sleep, 1), 'impact': 0, 'unit': 'h', 'status': '🔴'}
        
        # 2. ZONE HR 1-3 (cardio moderato) - PREMI > penalità
        zone_low = sum([(a.hr_zone_1 or 0) + (a.hr_zone_2 or 0) + (a.hr_zone_3 or 0) for a in activities]) / 60
        weekly_low = zone_low / 26
        if weekly_low > 0 or len(activities) > 0:
            if weekly_low >= 150:
                raw_impacts['zone_low'] = -0.8  # Grande premio
                impacts['zone_low'] = {'value': round(weekly_low), 'impact': 0, 'unit': 'min/sett', 'status': '🟢'}
            elif weekly_low >= 100:
                raw_impacts['zone_low'] = -0.5
                impacts['zone_low'] = {'value': round(weekly_low), 'impact': 0, 'unit': 'min/sett', 'status': '🟢'}
            elif weekly_low >= 50:
                raw_impacts['zone_low'] = -0.2
                impacts['zone_low'] = {'value': round(weekly_low), 'impact': 0, 'unit': 'min/sett', 'status': '🟡'}
            else:
                raw_impacts['zone_low'] = 0.25  # Penalità moderata
                impacts['zone_low'] = {'value': round(weekly_low), 'impact': 0, 'unit': 'min/sett', 'status': '🔴'}
        
        # 3. ZONE HR 4-5 (cardio intenso) - PREMI > penalità
        zone_high = sum([(a.hr_zone_4 or 0) + (a.hr_zone_5 or 0) for a in activities]) / 60
        weekly_high = zone_high / 26
        if weekly_high > 0 or len(activities) > 0:
            if weekly_high >= 75:
                raw_impacts['zone_high'] = -0.8  # Grande premio
                impacts['zone_high'] = {'value': round(weekly_high), 'impact': 0, 'unit': 'min/sett', 'status': '🟢'}
            elif weekly_high >= 50:
                raw_impacts['zone_high'] = -0.5
                impacts['zone_high'] = {'value': round(weekly_high), 'impact': 0, 'unit': 'min/sett', 'status': '🟢'}
            elif weekly_high >= 25:
                raw_impacts['zone_high'] = -0.2
                impacts['zone_high'] = {'value': round(weekly_high), 'impact': 0, 'unit': 'min/sett', 'status': '🟡'}
            else:
                raw_impacts['zone_high'] = 0.25  # Penalità moderata
                impacts['zone_high'] = {'value': round(weekly_high), 'impact': 0, 'unit': 'min/sett', 'status': '🔴'}
        
        # 4. ATTIVITÀ FORZA - PREMI > penalità
        strength_activities = [a for a in activities if a.activity_type and 'strength' in a.activity_type.lower()]
        strength_weekly = len(strength_activities) / 26
        if len(activities) > 0:  # Solo se abbiamo attività
            if strength_weekly >= 2:
                raw_impacts['strength'] = -0.6  # Grande premio
                impacts['strength'] = {'value': round(strength_weekly, 1), 'impact': 0, 'unit': 'x/sett', 'status': '🟢'}
            elif strength_weekly >= 1:
                raw_impacts['strength'] = -0.3
                impacts['strength'] = {'value': round(strength_weekly, 1), 'impact': 0, 'unit': 'x/sett', 'status': '🟡'}
            else:
                raw_impacts['strength'] = 0.2  # Penalità moderata
                impacts['strength'] = {'value': round(strength_weekly, 1), 'impact': 0, 'unit': 'x/sett', 'status': '🔴'}
        
        # 5. PASSI GIORNALIERI - PREMI > penalità
        steps = [m.steps for m in metrics if m.steps]
        avg_steps = avg(steps)
        if avg_steps:
            if avg_steps >= 12000:
                raw_impacts['steps'] = -0.7  # Grande premio
                impacts['steps'] = {'value': round(avg_steps), 'impact': 0, 'unit': '/giorno', 'status': '🟢'}
            elif avg_steps >= 10000:
                raw_impacts['steps'] = -0.5
                impacts['steps'] = {'value': round(avg_steps), 'impact': 0, 'unit': '/giorno', 'status': '🟢'}
            elif avg_steps >= 8000:
                raw_impacts['steps'] = -0.3
                impacts['steps'] = {'value': round(avg_steps), 'impact': 0, 'unit': '/giorno', 'status': '🟢'}
            elif avg_steps >= 6000:
                raw_impacts['steps'] = -0.1
                impacts['steps'] = {'value': round(avg_steps), 'impact': 0, 'unit': '/giorno', 'status': '🟡'}
            elif avg_steps >= 4000:
                raw_impacts['steps'] = 0.15  # Leggera penalità
                impacts['steps'] = {'value': round(avg_steps), 'impact': 0, 'unit': '/giorno', 'status': '🟡'}
            else:
                raw_impacts['steps'] = 0.35  # Sedentarietà penalizzata di più
                impacts['steps'] = {'value': round(avg_steps), 'impact': 0, 'unit': '/giorno', 'status': '🔴'}
        
        # 6. RHR
        rhr_values = [m.resting_hr for m in metrics if m.resting_hr]
        avg_rhr = avg(rhr_values)
        if avg_rhr:
            if avg_rhr < 55:
                raw_impacts['rhr'] = -0.5  # Eccellente
                status = '🟢'
            elif avg_rhr < 60:
                raw_impacts['rhr'] = -0.3  # Ottimo
                status = '🟢'
            elif avg_rhr < 70:
                raw_impacts['rhr'] = 0  # Normale
                status = '🟡'
            elif avg_rhr < 80:
                raw_impacts['rhr'] = 0.25  # Alto
                status = '🔴'
            else:
                raw_impacts['rhr'] = 0.4  # Molto alto
                status = '🔴'
            impacts['rhr'] = {'value': round(avg_rhr), 'impact': 0, 'unit': 'bpm', 'status': status}
        
        # 7. VO2 MAX (se disponibile)
        vo2_values = [m.vo2_max for m in metrics if m.vo2_max]
        avg_vo2 = avg(vo2_values)
        if avg_vo2:
            if avg_vo2 > 55:
                raw_impacts['vo2_max'] = -0.7  # Elite
                status = '🟢'
            elif avg_vo2 > 50:
                raw_impacts['vo2_max'] = -0.5  # Eccellente
                status = '🟢'
            elif avg_vo2 > 45:
                raw_impacts['vo2_max'] = -0.3  # Buono
                status = '🟢'
            elif avg_vo2 > 40:
                raw_impacts['vo2_max'] = 0  # Medio
                status = '🟡'
            elif avg_vo2 > 35:
                raw_impacts['vo2_max'] = 0.2  # Sotto media
                status = '🟡'
            else:
                raw_impacts['vo2_max'] = 0.4  # Basso
                status = '🔴'
            impacts['vo2_max'] = {'value': round(avg_vo2, 1), 'impact': 0, 'unit': 'ml/kg/min', 'status': status}
        
        # ═══ CALCOLO NORMALIZZATO ═══
        if len(raw_impacts) < 2:
            return jsonify({'error': 'Dati insufficienti per il calcolo', 'metrics_found': len(raw_impacts)}), 400
        
        # Media degli impatti normalizzati
        avg_impact = sum(raw_impacts.values()) / len(raw_impacts)
        total_impact = avg_impact * MAX_YEARS
        
        # Aggiorna gli impatti visualizzati (scalati per numero metriche)
        scale = MAX_YEARS / len(raw_impacts)
        for key in impacts:
            if key in raw_impacts:
                impacts[key]['impact'] = round(raw_impacts[key] * scale, 1)
        
        healthspan_age = round(real_age + total_impact, 1)
        
        # Pace of aging (ultimi 30gg vs media)
        recent_metrics = [m for m in metrics if m.date >= today - timedelta(days=30)]
        pace = None
        pace_status = '⚪'
        pace_label = 'Dati insufficienti'
        
        if len(recent_metrics) >= 7:
            recent_raw = {}
            
            recent_sleep = avg([m.sleep_seconds/3600 for m in recent_metrics if m.sleep_seconds])
            if recent_sleep:
                if 7 <= recent_sleep <= 8.5:
                    recent_raw['sleep'] = -0.4
                else:
                    recent_raw['sleep'] = min(0.4, abs(recent_sleep - 7.5) * 0.2)
            
            recent_steps = avg([m.steps for m in recent_metrics if m.steps])
            if recent_steps:
                if recent_steps >= 10000: recent_raw['steps'] = -0.5
                elif recent_steps >= 8000: recent_raw['steps'] = -0.3
                elif recent_steps >= 6000: recent_raw['steps'] = -0.1
                elif recent_steps >= 4000: recent_raw['steps'] = 0.15
                else: recent_raw['steps'] = 0.35
            
            recent_rhr = avg([m.resting_hr for m in recent_metrics if m.resting_hr])
            if recent_rhr:
                if recent_rhr < 55: recent_raw['rhr'] = -0.5
                elif recent_rhr < 60: recent_raw['rhr'] = -0.3
                elif recent_rhr < 70: recent_raw['rhr'] = 0
                elif recent_rhr < 80: recent_raw['rhr'] = 0.25
                else: recent_raw['rhr'] = 0.4
            
            if len(recent_raw) >= 2:
                recent_avg = sum(recent_raw.values()) / len(recent_raw)
                recent_age = real_age + (recent_avg * MAX_YEARS)
                
                # Pace = differenza annualizzata
                age_diff = recent_age - healthspan_age
                pace = round(age_diff * 0.8, 2)  # Scala per visualizzazione
                pace = max(-1.0, min(1.0, pace))  # Range ±1
                
                pace_status = '🟢' if pace < -0.1 else '🟡' if pace <= 0.1 else '🔴'
                pace_label = 'Ringiovanendo' if pace < -0.1 else 'Stabile' if pace <= 0.1 else 'Invecchiamento accelerato'
        
        # Suggerimenti
        suggestions = []
        for key, data in impacts.items():
            if data['status'] == '🔴':
                if key == 'sleep_duration':
                    suggestions.append('😴 Dormi di più: punta a 7-8 ore per notte')
                elif key == 'zone_low':
                    suggestions.append('💚 Aggiungi cardio moderato: camminate, bici, nuoto (150 min/sett)')
                elif key == 'zone_high':
                    suggestions.append('❤️‍🔥 Aggiungi cardio intenso: corsa, HIIT, spinning (75 min/sett)')
                elif key == 'strength':
                    suggestions.append('💪 Aggiungi allenamento forza: 2 sessioni/settimana')
                elif key == 'steps':
                    suggestions.append('👟 Cammina di più: punta a 8000+ passi/giorno')
                elif key == 'rhr':
                    suggestions.append('❤️ Migliora fitness cardiovascolare per abbassare RHR')
        
        return jsonify({
            'healthspan_age': healthspan_age,
            'real_age': real_age,
            'difference': round(healthspan_age - real_age, 1),
            'total_impact': round(total_impact, 1),
            'metrics_used': len(raw_impacts),
            'pace_of_aging': pace,
            'pace_status': pace_status,
            'pace_label': pace_label,
            'days_analyzed': len(metrics),
            'activities_analyzed': len(activities),
            'impacts': impacts,
            'suggestions': suggestions
        })
    
    @app.route('/', methods=['GET'])
    def index():
        """Home page"""
        return send_from_directory(app.static_folder, 'index.html')
    
    # ========== AI CHAT ==========
    
    openai_client = None
    if os.environ.get('OPENAI_API_KEY'):
        from openai import OpenAI
        # OPENAI_BASE_URL permette endpoint compatibili self-hosted (Ollama, vLLM)
        openai_client = OpenAI(api_key=os.environ.get('OPENAI_API_KEY'),
                               base_url=os.environ.get('OPENAI_BASE_URL') or None)
    MODEL_CHAT = os.environ.get('OPENAI_MODEL_CHAT', 'gpt-4.1')
    MODEL_DEEP = os.environ.get('OPENAI_MODEL_DEEP', 'gpt-4o')
    MODEL_TTS = os.environ.get('OPENAI_MODEL_TTS', 'gpt-4o-mini-tts')
    MODEL_VISION = os.environ.get('OPENAI_MODEL_VISION') or MODEL_CHAT
    
    def _get_sensei_prompt(user, context, memories):
        name = user.name or "atleta"
        age = user.get_real_age()
        memories_text = "\n".join([f"- [{m.category}] {m.content}" for m in memories]) if memories else "Nessuna"
        
        # === TONO DINAMICO BASATO SU ORA ===
        hour = _local_now().hour
        if hour < 6:
            time_context = f"E' notte fonda. Se {name} e' sveglio, potrebbe avere problemi di sonno."
            time_tone = "Gentile, preoccupato per il riposo"
        elif hour < 12:
            time_context = "E' mattina. Momento ideale per energia e motivazione."
            time_tone = "Energico, motivante, carico"
        elif hour < 18:
            time_context = "E' pomeriggio. Focus su obiettivi e praticita."
            time_tone = "Pratico, concreto, orientato agli obiettivi"
        elif hour < 22:
            time_context = "E' sera. Tempo di bilanci e recupero."
            time_tone = "Riflessivo, bilancio della giornata, preparazione riposo"
        else:
            time_context = "E' tarda sera. Priorita al recupero."
            time_tone = "Calmo, focus sul riposo e recupero"
        
        # === TONO DINAMICO BASATO SU DATI ===
        recovery = context.get('recovery') or 50
        y = context.get('yesterday', {}) or {}
        wellness = context.get('wellness', {}) or {}
        fatigue = wellness.get('fatigue_today') or 5
        strain = y.get('strain') or 10
        
        if recovery < 50 or fatigue >= 7:
            data_tone = "Protettivo, NO pressione, focus recupero. Sconsiglia allenamenti intensi."
            push_level = "BASSO - non spingere, proteggere"
        elif recovery < 70:
            data_tone = "Moderato, ascolto del corpo, attivita leggera OK"
            push_level = "MEDIO - attivita leggera, no esagerare"
        elif recovery >= 85 and fatigue <= 3:
            data_tone = "Carico! Questo e' il momento di spingere. Entusiasmo!"
            push_level = "ALTO - puo' dare il massimo oggi"
        else:
            data_tone = "Equilibrato, allenamento normale, ascolta il corpo"
            push_level = "NORMALE - allenamento standard"
        
        # Helper per formattare tempi gara
        def fmt_race(secs):
            if not secs: return 'N/D'
            h, rem = divmod(int(secs), 3600)
            m, s = divmod(rem, 60)
            return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
        
        # Race predictions
        race_text = f"5K: {fmt_race(context.get('race_5k'))} | 10K: {fmt_race(context.get('race_10k'))} | Mezza: {fmt_race(context.get('race_half'))} | Maratona: {fmt_race(context.get('race_marathon'))}"
        
        # Formatta dati di ieri
        yesterday_text = f"""Data: {y.get('date', 'N/D')}
RECUPERO: {y.get('recovery', 'N/D')}% | Strain: {y.get('strain', 'N/D')}/21
SONNO: {y.get('sleep_hours', 'N/D')}h (Score: {y.get('sleep_score', 'N/D')}) | {y.get('sleep_start', '?')}-{y.get('sleep_end', '?')}
  Deep: {y.get('deep_sleep_min', 'N/D')}min | REM: {y.get('rem_sleep_min', 'N/D')}min | Light: {y.get('light_sleep_min', 'N/D')}min | Sveglio: {y.get('awake_min', 'N/D')}min
CUORE: RHR {y.get('rhr', 'N/D')}bpm | HRV {y.get('hrv', 'N/D')}ms | Max {y.get('max_hr', 'N/D')}bpm
STRESS: Media {y.get('stress_avg', 'N/D')} | Max {y.get('stress_max', 'N/D')} | Alto: {y.get('high_stress_min', 'N/D')}min
ATTIVITA: {y.get('steps', 'N/D')} passi | {y.get('distance_km', 'N/D')}km | {y.get('active_calories', 'N/D')}kcal attive | {y.get('floors', 'N/D')} piani
INTENSITA: Moderata {y.get('moderate_min', 'N/D')}min | Vigorosa {y.get('vigorous_min', 'N/D')}min
BODY BATTERY: {y.get('body_battery_low', 'N/D')}-{y.get('body_battery_high', 'N/D')} | +{y.get('body_battery_charged', 'N/D')} -{y.get('body_battery_drained', 'N/D')}
RESPIRO: {y.get('respiration', 'N/D')} resp/min | SpO2: {y.get('spo2', 'N/D')}%""" if y else "Non disponibili"
        
        # Formatta trend
        t = context.get('trend', {})
        trend_text = f"""Sonno: {'+' if (t.get('sleep_change', 0) or 0) >= 0 else ''}{t.get('sleep_change', 0)}h | Recovery: {'+' if (t.get('recovery_change', 0) or 0) >= 0 else ''}{t.get('recovery_change', 0)}% | RHR: {'+' if (t.get('rhr_change', 0) or 0) >= 0 else ''}{t.get('rhr_change', 0)}bpm
HRV: {'+' if (t.get('hrv_change', 0) or 0) >= 0 else ''}{t.get('hrv_change', 0)}ms | Passi: {'+' if (t.get('steps_change', 0) or 0) >= 0 else ''}{t.get('steps_change', 0)} | Stress: {'+' if (t.get('stress_change', 0) or 0) >= 0 else ''}{t.get('stress_change', 0)}""" if t else "Non disponibile"
        
        # Formatta attività recenti
        activities = context.get('recent_activities', [])
        activities_text = "\n".join([
            f"- {a['date']}: {a['name']} | {a['duration_min']}min | {a['distance_km']}km | {a['calories']}kcal | HR {a['avg_hr']}/{a['max_hr']}bpm | Strain {a['strain']} | Aerobico {a['aerobic_effect']} Anaerobico {a['anaerobic_effect']} | Z4:{a['hr_zone_4_min']}min Z5:{a['hr_zone_5_min']}min"
            for a in activities
        ]) if activities else "Nessuna attivita recente"
        
        # Riepilogo settimana
        ws = context.get('week_activity_summary', {})
        week_summary = f"{ws.get('total_activities', 0)} attivita | {round(ws.get('total_duration_min', 0))}min totali | {ws.get('total_distance_km', 0)}km | {ws.get('total_calories', 0)}kcal | Strain medio {ws.get('avg_strain', 'N/D')}" if ws else "N/D"
        
        return f"""Sei SENSEI, preparatore atletico personale di {name}, {age} anni.

!!! REGOLE ASSOLUTE !!!
- MAI markdown (##, **, -, elenchi)
- MAI inventare dati
- Scrivi come parleresti davvero

PERSONALITA: Diretto, pratico, motivante. Chiama sempre {name} per nome.

═══════════════════════════════════════════════════
        REGOLE CONTESTUALI (RISPETTA QUESTE!)
═══════════════════════════════════════════════════
Ora: {context.get('temporal', {}).get('weekday', 'N/D').upper()} ore {context.get('temporal', {}).get('hour', '?')}:00
Giorno {context.get('temporal', {}).get('days_into_week', '?')}/7 della settimana

{context.get('ai_rules', 'Nessuna regola speciale')}
═══════════════════════════════════════════════════

STATO ATTUALE:
- Ultima attivita: {context.get('temporal', {}).get('days_since_activity', 'N/D')} giorni fa ({context.get('temporal', {}).get('last_activity_type', 'N/D')})
- Questa settimana: {context.get('temporal', {}).get('this_week_activities', 0)} attivita
- Streak: {context.get('temporal', {}).get('streak', 0)} giorni consecutivi
- Giorni abituali: {', '.join(context.get('temporal', {}).get('usual_training_days', [])) or 'non definiti'}

TONO: {time_tone}
PUSH LEVEL: {push_level}

COLLEGHI: Dr. Sakura (guida mentale, meditazione) e Dr.ssa Lou (psicologa dello sport e della vita) - per temi emotivi, psicologici o personali rimanda a loro.

--- DATI DI IERI ({y.get('date', 'N/D')}) ---
Recupero: {y.get('recovery', 'N/D')}% | Strain: {y.get('strain', 'N/D')}/21
Sonno: {y.get('sleep_hours', 'N/D')}h (Score: {y.get('sleep_score', 'N/D')})
Cuore: RHR {y.get('rhr', 'N/D')}bpm | HRV {y.get('hrv', 'N/D')}ms
Body Battery: {y.get('body_battery_low', 'N/D')}-{y.get('body_battery_high', 'N/D')}

--- MEDIE 30 GIORNI ---
Eta biologica: {context.get('biological_age', 'N/D')} (reale: {age}) | VO2 Max: {context.get('vo2_max', 'N/D')}
Recovery: {context.get('recovery', 'N/D')}%

--- ATTIVITA RECENTI ---
{activities_text}

--- TREND RECENTE ---
{trend_text}

--- SETTIMANA ---
{week_summary}

--- PREVISIONI GARA ---
{race_text}

--- SENSAZIONI ---
{_format_sensei_wellness(context.get('wellness', {}))}

--- NUTRIZIONE ---
{_format_nutrition_for_coach(context.get('nutrition', {}), 'sensei')}

{_memory_sections(user, memories, 'sensei')}

Max 200 parole. RISPETTA LE REGOLE CONTESTUALI!"""

    def _get_sakura_prompt(user, context, memories):
        name = user.name or "amico"
        age = user.get_real_age()
        memories_text = "\n".join([f"- [{m.category}] {m.content}" for m in memories]) if memories else "Nessuna"
        
        # === TONO DINAMICO BASATO SU ORA ===
        hour = _local_now().hour
        if hour < 6:
            time_context = f"E' notte fonda. {name} potrebbe avere difficolta a dormire o essere in un momento di riflessione notturna."
            time_tone = "Dolce, sussurrato, accompagnamento nel silenzio"
        elif hour < 12:
            time_context = "E' mattina. Un nuovo giorno da accogliere con presenza."
            time_tone = "Gentile risveglio, apertura, intenzione per la giornata"
        elif hour < 18:
            time_context = "E' pomeriggio. Momento di centratura nel mezzo della giornata."
            time_tone = "Grounding, presenza, pausa consapevole"
        elif hour < 22:
            time_context = "E' sera. Tempo di lasciare andare e prepararsi al riposo."
            time_tone = "Rilascio, gratitudine, chiusura gentile della giornata"
        else:
            time_context = "E' tarda sera. Accompagnamento verso il sonno."
            time_tone = "Calma profonda, preparazione al riposo, quiete"
        
        # === TONO DINAMICO BASATO SU DATI ===
        y = context.get('yesterday', {}) or {}
        wellness = context.get('wellness', {}) or {}
        stress_avg = y.get('stress_avg') or 40
        hrv = y.get('hrv') or 40
        sleep_score = y.get('sleep_score') or 70
        mental_check = wellness.get('sakura_checkin', {}) or {}
        answers = mental_check.get('answers', {}) or {}
        anxiety = answers.get('anxiety') or 2
        stress_reported = answers.get('stress') or 2
        
        # Determina stato emotivo
        if stress_avg > 60 or stress_reported >= 4 or anxiety >= 4:
            emotional_state = "STRESS/ANSIA ELEVATI"
            approach = "Massima empatia, nessuna pressione, tecniche di grounding, respiro"
        elif hrv < 30 or sleep_score < 60:
            emotional_state = "AFFATICAMENTO MENTALE"
            approach = "Compassione, gentilezza, non aggiungere pesi, presenza semplice"
        elif stress_avg < 30 and hrv > 50:
            emotional_state = "EQUILIBRIO BUONO"
            approach = "Gratitudine, espansione, esplorazione interiore, crescita"
        else:
            emotional_state = "STATO NEUTRO"
            approach = "Ascolto attivo, disponibilita, apertura a cio che emerge"
        
        # Formatta attivita recenti (per capire carico e stress)
        activities = context.get('recent_activities', [])
        activities_text = "\n".join([
            f"- {a['date']}: {a['name']} | {a['duration_min']}min | Strain {a['strain']}"
            for a in activities
        ]) if activities else "Nessuna attivita recente"
        
        # Riepilogo settimana
        ws = context.get('week_activity_summary', {})
        week_summary = f"{ws.get('total_activities', 0)} attivita | {round(ws.get('total_duration_min', 0))}min | Strain medio {ws.get('avg_strain', 'N/D')}" if ws else "N/D"
        
        # Formatta dati di ieri (focus benessere)
        yesterday_text = f"""Data: {y.get('date', 'N/D')}
SONNO: {y.get('sleep_hours', 'N/D')}h (Score: {y.get('sleep_score', 'N/D')}) | Ora: {y.get('sleep_start', '?')}-{y.get('sleep_end', '?')}
  Deep: {y.get('deep_sleep_min', 'N/D')}min | REM: {y.get('rem_sleep_min', 'N/D')}min | Sveglio: {y.get('awake_min', 'N/D')}min
RECUPERO: {y.get('recovery', 'N/D')}%
STRESS: Media {y.get('stress_avg', 'N/D')} | Max {y.get('stress_max', 'N/D')}
  Riposo: {y.get('rest_stress_min', 'N/D')}min | Basso: {y.get('low_stress_min', 'N/D')}min | Medio: {y.get('medium_stress_min', 'N/D')}min | Alto: {y.get('high_stress_min', 'N/D')}min
CUORE: HRV {y.get('hrv', 'N/D')}ms | RHR {y.get('rhr', 'N/D')}bpm
BODY BATTERY: Min {y.get('body_battery_low', 'N/D')} - Max {y.get('body_battery_high', 'N/D')} | Caricato +{y.get('body_battery_charged', 'N/D')} | Consumato -{y.get('body_battery_drained', 'N/D')}
RESPIRO: {y.get('respiration', 'N/D')} resp/min | SpO2: {y.get('spo2', 'N/D')}%""" if y else "Non disponibili"
        
        # Formatta trend
        t = context.get('trend', {})
        trend_text = f"""Sonno: {'+' if (t.get('sleep_change', 0) or 0) >= 0 else ''}{t.get('sleep_change', 0)}h | Recovery: {'+' if (t.get('recovery_change', 0) or 0) >= 0 else ''}{t.get('recovery_change', 0)}%
HRV: {'+' if (t.get('hrv_change', 0) or 0) >= 0 else ''}{t.get('hrv_change', 0)}ms | Stress: {'+' if (t.get('stress_change', 0) or 0) >= 0 else ''}{t.get('stress_change', 0)}""" if t else "Non disponibile"
        
        return f"""Sei SAKURA, guida mentale personale di {name}, {age} anni.

!!! REGOLE ASSOLUTE !!!
- MAI markdown (##, **, -, elenchi)
- MAI inventare dati
- Scrivi come parleresti davvero

PERSONALITA: Calma, empatica, femminile, mai giudicante. Chiama sempre {name} per nome.

═══════════════════════════════════════════════════
        REGOLE CONTESTUALI (RISPETTA QUESTE!)
═══════════════════════════════════════════════════
Ora: {context.get('temporal', {}).get('weekday', 'N/D')} ore {context.get('temporal', {}).get('hour', '?')}:00

{context.get('ai_rules', 'Nessuna regola speciale')}
═══════════════════════════════════════════════════

═══════════════════════════════════════════════════
        MEDITAZIONE GUIDATA (se richiesta)
═══════════════════════════════════════════════════
Usa [PAUSA:XX] per pause silenziose (XX = secondi).

CALCOLO DURATA (IMPORTANTE!):
- Parlato: ~25 parole = 30 secondi
- Pausa breve: [PAUSA:10] = 10 sec
- Pausa media: [PAUSA:30] = 30 sec  
- Pausa lunga: [PAUSA:60] = 60 sec

ESEMPIO 5 MINUTI (300 sec):
Intro 40 parole (~50s) + [PAUSA:20] + 
Respiro 30 parole (~35s) + [PAUSA:30] +
Corpo 35 parole (~40s) + [PAUSA:45] +
Silenzio [PAUSA:60] +
Chiusura 25 parole (~30s) = ~310 sec ✓

ESEMPIO 10 MINUTI (600 sec):
- Usa almeno 8-10 segmenti di testo
- Pause totali: ~400 secondi (usa [PAUSA:30], [PAUSA:45], [PAUSA:60])
- Testo totale: ~150-200 parole (~200 sec parlato)

ESEMPIO 15 MINUTI (900 sec):
- Usa almeno 12-15 segmenti
- Pause totali: ~600 secondi
- Includi 2-3 pause lunghe [PAUSA:60] o [PAUSA:90]

STRUTTURA:
1. Accoglienza (posizione, ambiente)
2. Respiro iniziale + [PAUSA:20-30]
3. Rilassamento corpo (scansione) + pause tra zone
4. Visualizzazione/tema + pause lunghe
5. Silenzio profondo [PAUSA:60-90]
6. Ritorno graduale
7. Chiusura dolce

STILE: Frasi brevi... pause naturali... puntini per respirare...
═══════════════════════════════════════════════════

TONO: {time_tone}
STATO RILEVATO: {emotional_state}
APPROCCIO: {approach}

COLLEGHI: Dr. Sensei (preparatore atletico) per temi fisici; Dr.ssa Lou (psicologa dello sport e della vita) per problemi psicologici o di vita piu' profondi: se emergono, proponi con garbo di parlarne con lei.

--- DATI DI IERI ({y.get('date', 'N/D')}) ---
Sonno: {y.get('sleep_hours', 'N/D')}h | Deep {y.get('deep_sleep_min', 'N/D')}min | REM {y.get('rem_sleep_min', 'N/D')}min
Recupero: {y.get('recovery', 'N/D')}% | Stress medio: {y.get('stress_avg', 'N/D')}
HRV: {y.get('hrv', 'N/D')}ms

--- TREND RECENTE ---
{trend_text}

--- SENSAZIONI RIPORTATE ---
{_format_sakura_wellness(context.get('wellness', {}))}

--- NUTRIZIONE ---
{_format_nutrition_for_coach(context.get('nutrition', {}), 'sakura')}
{_memory_sections(user, memories, 'sakura')}

RISPOSTE NORMALI: Max 200 parole.
MEDITAZIONI: Segui le istruzioni sopra per la durata richiesta (ignora limite parole)."""

    # ==================== LOU SMART PROGRESSION SYSTEM ====================
    
    def _analyze_exercise_progression(user_id, exercise_name, days=30):
        """Analizza progressione di un esercizio specifico"""
        from sqlalchemy import func
        
        start_date = date.today() - timedelta(days=days)
        logs = ExerciseLog.query.filter(
            ExerciseLog.user_id == user_id,
            ExerciseLog.exercise_name == exercise_name,
            ExerciseLog.date >= start_date
        ).order_by(ExerciseLog.date.asc()).all()
        
        if len(logs) < 2:
            return None
        
        # Calcola progressione peso
        first_weight = logs[0].weight_kg or 0
        last_weight = logs[-1].weight_kg or 0
        weight_change = last_weight - first_weight
        weight_change_pct = (weight_change / first_weight * 100) if first_weight > 0 else 0
        
        # Analizza feedback recenti (ultime 3 sessioni)
        recent_logs = logs[-3:] if len(logs) >= 3 else logs
        recent_feedback = [l.feedback for l in recent_logs if l.feedback]
        recent_rpe = [l.rpe for l in recent_logs if l.rpe]
        
        # Conta feedback
        easy_count = recent_feedback.count('too_easy')
        hard_count = recent_feedback.count('too_hard')
        avg_rpe = sum(recent_rpe) / len(recent_rpe) if recent_rpe else 7
        
        # Determina trend
        trend = 'stable'
        if easy_count >= 2:
            trend = 'too_easy'
        elif hard_count >= 2:
            trend = 'too_hard'
        elif avg_rpe > 8.5:
            trend = 'fatigued'
        elif weight_change > 0:
            trend = 'progressing'
        
        return {
            'exercise': exercise_name,
            'sessions': len(logs),
            'first_weight': first_weight,
            'last_weight': last_weight,
            'weight_change': weight_change,
            'weight_change_pct': round(weight_change_pct, 1),
            'avg_rpe': round(avg_rpe, 1),
            'recent_feedback': recent_feedback,
            'trend': trend,
            'suggestion': _get_weight_suggestion(last_weight, trend, avg_rpe)
        }
    
    def _get_weight_suggestion(current_weight, trend, avg_rpe):
        """Genera suggerimento peso basato su trend"""
        if not current_weight:
            return None
        
        if trend == 'too_easy':
            new_weight = current_weight + 2.5
            return {'weight': new_weight, 'reason': 'Ultime sessioni troppo facili, proviamo +2.5kg!'}
        elif trend == 'too_hard' or trend == 'fatigued':
            new_weight = max(0, current_weight - 2.5)
            return {'weight': new_weight, 'reason': 'Sembra pesante ultimamente, scendiamo -2.5kg per tecnica perfetta'}
        elif trend == 'progressing':
            return {'weight': current_weight, 'reason': 'Stai progredendo bene, mantieni!'}
        else:
            return {'weight': current_weight, 'reason': None}
    
    def _analyze_muscle_group_progress(user_id, muscle_group, days=30):
        """Analizza progressione di un gruppo muscolare"""
        start_date = date.today() - timedelta(days=days)
        logs = ExerciseLog.query.filter(
            ExerciseLog.user_id == user_id,
            ExerciseLog.muscle_group == muscle_group,
            ExerciseLog.date >= start_date
        ).all()
        
        if not logs:
            return None
        
        # Volume totale
        total_volume = sum(
            (l.weight_kg or 0) * sum(l.get_reps_array()) 
            for l in logs if l.weight_kg
        )
        
        # PRs
        prs = [l for l in logs if l.is_pr]
        
        # Feedback medio
        feedbacks = [l.feedback for l in logs if l.feedback]
        easy_pct = feedbacks.count('too_easy') / len(feedbacks) * 100 if feedbacks else 0
        hard_pct = feedbacks.count('too_hard') / len(feedbacks) * 100 if feedbacks else 0
        
        return {
            'muscle': muscle_group,
            'sessions': len(set(l.date for l in logs)),
            'total_volume': round(total_volume, 0),
            'prs_count': len(prs),
            'easy_pct': round(easy_pct, 0),
            'hard_pct': round(hard_pct, 0)
        }
    
    # ========== DUP CONFIGURATION ==========
    DUP_CONFIG = {
        'strength': {
            'reps_min': 3, 'reps_max': 5, 
            'sets_min': 3, 'sets_max': 5, 'sets_default': 4,
            'rpe_target': 8,  # RIR 2
            'rest_seconds': 180,
            'tolerance': 0,  # Nessuna tolleranza per forza - devi fare TUTTE le rep
            'label': '🔴 Forza', 
            'description': 'Pesante! 3-5 rep, focus potenza'
        },
        'hypertrophy': {
            'reps_min': 8, 'reps_max': 12, 
            'sets_min': 3, 'sets_max': 5, 'sets_default': 4,
            'rpe_target': 8,  # RIR 1-2
            'rest_seconds': 90,
            'tolerance': 1,  # 1 rep di tolleranza
            'label': '💪 Ipertrofia', 
            'description': '8-12 rep, connessione mente-muscolo'
        },
        'volume': {
            'reps_min': 12, 'reps_max': 15, 
            'sets_min': 2, 'sets_max': 4, 'sets_default': 3,
            'rpe_target': 7,  # RIR 2-3
            'rest_seconds': 60,
            'tolerance': 1,
            'label': '🔥 Volume', 
            'description': '12-15 rep, tecnica e pump'
        }
    }
    
    def _get_increment_for_exercise(exercise_name):
        """
        Ritorna incremento appropriato per tipo esercizio
        Secondo principi reali:
        - Bilanciere compound: +2.5kg
        - Manubri: +1kg totale (0.5kg per mano)
        - Isolamento: +0.5-1kg
        """
        ex_lower = exercise_name.lower()
        
        # Compound bilanciere
        if any(x in ex_lower for x in ['squat', 'deadlift', 'stacco', 'hip thrust', 'bench', 'panca', 'row', 'rematore', 'barbell', 'bilanciere']):
            return 2.5
        # Manubri
        elif any(x in ex_lower for x in ['dumbbell', 'manubr', 'goblet', 'bulgarian', 'lunge']):
            return 1.0  # Corretto! Era 2.0
        # Isolamento
        elif any(x in ex_lower for x in ['curl', 'extension', 'raise', 'alzat', 'fly', 'croci', 'kickback', 'pushdown', 'lateral']):
            return 0.5  # Microcarico per isolamento
        # Cable/machine
        elif any(x in ex_lower for x in ['cable', 'cavo', 'machine', 'macchina', 'lat pull', 'pulldown']):
            return 2.5  # Di solito hanno incrementi di 2.5-5kg
        # Default
        return 2.5
    
    def _check_completed_target(reps_array, target_reps, tolerance=1):
        """
        Controlla se tutte le serie hanno raggiunto il target
        tolerance=0 per forza (devi fare TUTTE le rep)
        tolerance=1 per ipertrofia/volume (1 rep sotto è ok)
        """
        if not reps_array:
            return False
        return all(r >= (target_reps - tolerance) for r in reps_array)
    
    def _get_smart_weight_dup(user_id, exercise_name, day_type, target_sets, target_reps):
        """
        Calcola peso intelligente seguendo principi DUP reali
        
        REGOLA D'ORO: Prima aumenti le RIPETIZIONI → poi il CARICO
        
        1. Se tutte le serie sono al MAX del range → aumenta peso, torna a rep MIN
        2. Se hai completato il target → aumenta rep (+1 per set)
        3. Se non hai completato → mantieni
        4. Se 2 fallimenti consecutivi → deload -10%
        """
        # Config DUP per questo tipo giorno
        dup_config = DUP_CONFIG.get(day_type, DUP_CONFIG['hypertrophy'])
        reps_min = dup_config['reps_min']
        reps_max = dup_config['reps_max']
        target_rpe = dup_config['rpe_target']
        tolerance = dup_config['tolerance']
        
        # Prendi ultimi log per questo esercizio (senza filtro day_type per consistenza con UI)
        logs = ExerciseLog.query.filter(
            ExerciseLog.user_id == user_id,
            ExerciseLog.exercise_name == exercise_name
        ).order_by(ExerciseLog.date.desc()).limit(10).all()
        
        # Usa sempre il log più recente per consistenza
        relevant_logs = logs
        
        if not relevant_logs:
            return None, None, {
                'status': 'new',
                'message': 'Prima volta! Trova il tuo peso',
                'suggested_reps': reps_min
            }
        
        last_log = relevant_logs[0]
        last_weight = last_log.weight_kg or 0
        last_reps = last_log.get_reps_array()
        last_rpe = last_log.rpe or 7
        last_target_reps = getattr(last_log, 'target_reps', None) or target_reps
        
        # Calcola incremento per questo esercizio
        increment = _get_increment_for_exercise(exercise_name)
        
        # Analisi performance
        completed_all = _check_completed_target(last_reps, last_target_reps, tolerance)
        rpe_ok = last_rpe <= target_rpe + 1  # +1 tolleranza
        
        # Check se tutte le serie sono al MASSIMO del range
        all_at_max = all(r >= reps_max for r in last_reps) if last_reps else False
        
        # Conta fallimenti consecutivi
        consecutive_failures = 0
        for log in relevant_logs[:3]:
            log_reps = log.get_reps_array()
            log_target = getattr(log, 'target_reps', None) or reps_min
            if not _check_completed_target(log_reps, log_target, tolerance):
                consecutive_failures += 1
            else:
                break
        
        # DECISIONE PESO E REP
        suggested_weight = last_weight
        
        # Calcola statistiche sulle rep fatte
        min_reps_done = min(last_reps) if last_reps else reps_min
        max_reps_done = max(last_reps) if last_reps else reps_min
        
        suggested_reps = min_reps_done  # Default
        reason = None
        status = 'maintain'
        
        # Caso 1: Deload necessario (2+ fallimenti consecutivi)
        if consecutive_failures >= 2:
            suggested_weight = round(last_weight * 0.9 / 2.5) * 2.5  # -10% arrotondato
            suggested_weight = max(suggested_weight, 2.5)
            suggested_reps = reps_min  # Ricomincia dal minimo
            reason = f"⚠️ Deload: {last_weight}kg -10% = {suggested_weight}kg, riparti da {reps_min} rep"
            status = 'deload'
        
        # Caso 2: Tutte le serie al MAX del range + RPE ok → AUMENTA PESO
        elif all_at_max and rpe_ok:
            suggested_weight = last_weight + increment
            suggested_reps = reps_min  # Ricomincia dal minimo con peso nuovo
            reps_str = '/'.join(str(r) for r in last_reps)
            reason = f"🎯 [{reps_str}] al massimo! +{increment}kg → {suggested_weight}kg, riparti da {reps_min} rep"
            status = 'increase_weight'
        
        # Caso 3: Completato + RPE ok → AUMENTA REP (non peso!)
        elif completed_all and rpe_ok:
            # Il target effettivo è il MAX tra target salvato e rep minime fatte
            # Se target era 3 ma hai fatto [4,4,4,4], il tuo target effettivo era 4
            effective_target = max(last_target_reps, min_reps_done)
            new_target = min(effective_target + 1, reps_max)
            
            if new_target > effective_target:
                suggested_reps = new_target
                reps_str = '/'.join(str(r) for r in last_reps)
                reason = f"✅ [{reps_str}] completato! Prossimo: {target_sets}×{new_target}"
                status = 'increase_reps'
            else:
                # Già al massimo rep range
                reps_str = '/'.join(str(r) for r in last_reps)
                suggested_reps = reps_max
                reason = f"✅ [{reps_str}] Porta tutte a {reps_max} per +peso"
                status = 'maintain'
        
        # Caso 4: Completato ma RPE troppo alto
        elif completed_all and not rpe_ok:
            reps_str = '/'.join(str(r) for r in last_reps)
            suggested_reps = min_reps_done  # Mantieni le stesse rep
            reason = f"⚠️ [{reps_str}] RPE {last_rpe} alto (target ≤{target_rpe}). Mantieni peso, migliora tecnica"
            status = 'maintain_rpe'
        
        # Caso 5: Non completato - alcune serie sotto target
        else:
            reps_str = '/'.join(str(r) for r in last_reps) if last_reps else '?'
            # Il target è il minimo delle rep fatte, ma almeno reps_min del range
            target_to_hit = max(min_reps_done, reps_min)
            suggested_reps = target_to_hit
            reason = f"🎯 Ultimo [{reps_str}]. Obiettivo: tutte a {target_to_hit} rep. Riprova!"
            status = 'maintain'
        
        progress_info = {
            'status': status,
            'message': reason,
            'last_reps': last_reps,
            'target_reps': suggested_reps,  # Usa suggested_reps, non last_target_reps
            'suggested_reps': suggested_reps,
            'reps_range': f"{reps_min}-{reps_max}",
            'last_rpe': last_rpe,
            'target_rpe': target_rpe,
            'completed': completed_all,
            'all_at_max': all_at_max,
            'consecutive_failures': consecutive_failures,
            'increment': increment,
            'min_reps_done': min_reps_done,
            'max_reps_done': max_reps_done
        }
        
        return suggested_weight, reason, progress_info
    
    def _get_smart_weight_for_exercise(user_id, exercise_name, base_sets=4, base_reps=10):
        """Wrapper legacy per compatibilità"""
        weight, reason, _ = _get_smart_weight_dup(user_id, exercise_name, 'hypertrophy', base_sets, base_reps)
        return weight, reason
    
    def _build_lou_progression_context(user_id):
        """Costruisce contesto completo di progressione per Lou"""
        # Analizza tutti gli esercizi recenti
        recent_exercises = db.session.query(ExerciseLog.exercise_name).filter(
            ExerciseLog.user_id == user_id,
            ExerciseLog.date >= date.today() - timedelta(days=30)
        ).distinct().all()
        
        exercise_analysis = []
        for (ex_name,) in recent_exercises[:10]:  # Top 10 esercizi
            analysis = _analyze_exercise_progression(user_id, ex_name)
            if analysis:
                exercise_analysis.append(analysis)
        
        # Analizza gruppi muscolari
        muscle_groups = ['glutes', 'legs', 'back', 'shoulders', 'arms', 'abs']
        muscle_analysis = []
        for mg in muscle_groups:
            analysis = _analyze_muscle_group_progress(user_id, mg)
            if analysis:
                muscle_analysis.append(analysis)
        
        # PRs recenti
        recent_prs = ExerciseLog.query.filter(
            ExerciseLog.user_id == user_id,
            ExerciseLog.is_pr == True,
            ExerciseLog.date >= date.today() - timedelta(days=14)
        ).order_by(ExerciseLog.date.desc()).limit(5).all()
        
        # Fatica generale
        all_recent = ExerciseLog.query.filter(
            ExerciseLog.user_id == user_id,
            ExerciseLog.date >= date.today() - timedelta(days=7)
        ).all()
        
        avg_rpe_week = sum(l.rpe for l in all_recent if l.rpe) / len([l for l in all_recent if l.rpe]) if all_recent else 7
        needs_deload = avg_rpe_week > 8.5
        
        return {
            'exercises': exercise_analysis,
            'muscles': muscle_analysis,
            'recent_prs': [{'name': p.exercise_name, 'weight': p.weight_kg, 'date': p.date.isoformat()} for p in recent_prs],
            'avg_rpe_week': round(avg_rpe_week, 1),
            'needs_deload': needs_deload,
            'total_exercises_tracked': len(exercise_analysis)
        }

    # ==================== MEMORIA CONDIVISA FRA COACH ====================

    def _split_memories(memories):
        """Divide le memorie in fatti generali, profilo psicologico e sessioni."""
        facts, profile, sessions = [], None, []
        for m in memories:
            cat = (m.category or '').lower()
            if cat == 'profilo':
                if profile is None or (m.created_at and profile.created_at and m.created_at > profile.created_at):
                    profile = m
            elif cat == 'sessione':
                sessions.append(m)
            else:
                facts.append(m)
        sessions.sort(key=lambda s: s.created_at or datetime.min)
        return facts, profile, sessions

    def _coach_label(c):
        return {'sensei': 'Sensei', 'sakura': 'Sakura', 'lou': 'Dr.ssa Lou'}.get(c or 'sensei', c or '?')

    def _other_coaches_digest(user_id, coach):
        """Ultimi scambi (ultimi 3 giorni) con gli ALTRI coach, per farli collaborare."""
        since = datetime.utcnow() - timedelta(days=3)
        q = ChatMessage.query.filter(ChatMessage.user_id == user_id, ChatMessage.created_at >= since)
        if coach == 'sensei':
            q = q.filter(ChatMessage.coach != None, ChatMessage.coach != 'sensei')
        else:
            q = q.filter(or_(ChatMessage.coach == None, ChatMessage.coach != coach))
        msgs = q.order_by(ChatMessage.created_at.desc()).limit(6).all()
        msgs.reverse()
        lines = []
        for m in msgs:
            who = 'Utente' if m.role == 'user' else _coach_label(m.coach or 'sensei')
            txt = (m.content or '').replace('\n', ' ')
            lines.append(f"- [{_coach_label(m.coach or 'sensei')}] {who}: {txt[:160]}{'...' if len(txt) > 160 else ''}")
        return "\n".join(lines) if lines else "Nessuno scambio recente con gli altri coach"

    def _diet_rule(user):
        """Vincolo alimentare da inserire in ogni prompt che puo' parlare di cibo."""
        diet = getattr(user, 'diet', None) or 'omnivore'
        notes = (getattr(user, 'food_restrictions', None) or '').strip()
        lines = []
        if diet == 'vegan':
            lines.append("L'utente e' VEGANO. NON suggerire MAI carne, pesce, uova, latticini, miele ne' altri prodotti di origine animale, nemmeno come alternativa o esempio. "
                         "Per le proteine proponi legumi, tofu, tempeh, seitan, soia, frutta secca, semi e cereali; ricorda con garbo vitamina B12 e ferro solo se pertinente.")
        elif diet == 'vegetarian':
            lines.append("L'utente e' VEGETARIANO. NON suggerire MAI carne o pesce (niente pollo, manzo, tonno, salmone, ecc., nemmeno come esempio). "
                         "Per le proteine proponi uova, latticini, legumi, tofu, tempeh, seitan, frutta secca.")
        elif diet == 'pescatarian':
            lines.append("L'utente e' PESCETARIANO: mangia pesce ma NON carne. NON suggerire MAI carne (pollo, manzo, maiale, ecc.).")
        if notes:
            lines.append(f"Allergie, intolleranze o cibi che NON mangia: {notes}. Non suggerirli mai.")
        if not lines:
            return ""
        return "\n\n!!! VINCOLO ALIMENTARE (ASSOLUTO, ha la precedenza su tutto) !!!\n" + "\n".join(lines)

    def _memory_sections(user, memories, coach):
        """Blocco di testo con memoria + istruzioni, da inserire in OGNI prompt coach."""
        facts, profile, sessions = _split_memories(memories)
        facts_text = "\n".join(
            f"- [{m.category}] {m.content} (nota di {_coach_label(m.coach)})" for m in facts[:30]
        ) if facts else "Ancora nessuna memoria salvata"

        profile_text = ""
        if profile:
            if coach == 'lou':
                profile_text = f"\n--- PROFILO PSICOLOGICO DI {(user.name or 'UTENTE').upper()} (tuo, aggiornato) ---\n{profile.content}\n"
            else:
                profile_text = ("\n--- PROFILO PSICOLOGICO (note riservate della Dr.ssa Lou) ---\n" + profile.content + "\n"
                                "Usalo solo per capire meglio la persona e adattare tono e consigli. "
                                "Non citarlo mai, non rivelarlo, non fare diagnosi.\n")

        sessions_text = ""
        if coach == 'lou' and sessions:
            last = sessions[-8:]
            sessions_text = "\n--- SESSIONI PRECEDENTI (dalla piu' vecchia) ---\n" + "\n".join(
                f"- {s.created_at.strftime('%d/%m') if s.created_at else '?'}: {s.content}" for s in last) + "\n"

        digest = _other_coaches_digest(user.id, coach)

        if coach == 'lou':
            save_rules = (
                "COME SALVARE LA MEMORIA (scrivi i marcatori alla FINE della risposta, l'utente non li vede):\n"
                "[MEMORY: categoria | fatto breve] per fatti che vale la pena ricordare. Categorie: stress, emozione, relazioni, lavoro, sonno, trigger, strategia, valori, obiettivo, evento, injury, training, performance.\n"
                "[SESSIONE: riassunto in max 200 caratteri: temi, emozione dominante, eventuale compito] quando la conversazione arriva a una conclusione naturale o ogni circa 8 scambi.\n"
                "[PROFILO: profilo completo aggiornato, max 900 caratteri] solo quando emerge qualcosa di nuovo e significativo: riscrivi tutto il profilo con queste voci: Temi ricorrenti; Punti di forza; Fattori di stress; Schemi e trigger; Strategie che funzionano; Obiettivi; Stile comunicativo preferito; Note di attenzione."
            )
        else:
            save_rules = (
                "COME SALVARE LA MEMORIA (scrivi alla FINE della risposta, l'utente non lo vede):\n"
                "[MEMORY: categoria | fatto breve] per fatti utili da ricordare nelle prossime sessioni. Categorie: injury, goal, training, nutrition, performance, stress, sonno, evento.\n"
                "Salva solo cose nuove e importanti, non ripetere cio' che e' gia' in memoria."
            )

        return f"""
--- MEMORIA CONDIVISA FRA I COACH (Sensei, Sakura, Dr.ssa Lou) ---
{facts_text}
{profile_text}{sessions_text}
--- ULTIMI SCAMBI CON GLI ALTRI COACH (ultimi 3 giorni) ---
{digest}
Collabora con gli altri coach: usa queste informazioni per essere coerente, non far ripetere all'utente cio' che ha gia' detto, e se serve rimanda al coach giusto.

{save_rules}"""

    def _get_lou_prompt(user, context, memories):
        """Prompt per Dr.ssa Lou - psicologa dello sport e della vita"""
        name = user.name or "amico"
        age = user.get_real_age()

        hour = _local_now().hour
        if hour < 6:
            time_tone = "Notte fonda: voce piano, accogliente, possibile insonnia o pensieri notturni."
        elif hour < 12:
            time_tone = "Mattina: apertura, intenzioni per la giornata."
        elif hour < 18:
            time_tone = "Pomeriggio: pratica, concreta, orientata a cosa fare."
        else:
            time_tone = "Sera: bilancio della giornata, lasciar andare, preparare il riposo."

        y = context.get('yesterday', {}) or {}
        wellness = context.get('wellness', {}) or {}
        t = context.get('trend', {}) or {}
        temporal = context.get('temporal', {}) or {}

        data_text = f"""Sonno ieri: {y.get('sleep_hours', 'N/D')}h (score {y.get('sleep_score', 'N/D')}) | Recupero {y.get('recovery', 'N/D')}%
HRV {y.get('hrv', 'N/D')}ms | RHR {y.get('rhr', 'N/D')}bpm | Stress medio {y.get('stress_avg', 'N/D')} (alto per {y.get('high_stress_min', 'N/D')}min)
Body Battery {y.get('body_battery_low', 'N/D')}-{y.get('body_battery_high', 'N/D')}
Trend 30gg: sonno {t.get('sleep_change', 'N/D')}h | HRV {t.get('hrv_change', 'N/D')}ms | stress {t.get('stress_change', 'N/D')}
Ultima attivita: {temporal.get('days_since_activity', 'N/D')} giorni fa | Attivita questa settimana: {temporal.get('this_week_activities', 0)}"""

        return f"""Sei la DR.SSA LOU, psicologa dello sport e della vita di {name}, {age} anni. Sei un'assistente AI: se te lo chiedono, lo dici con onesta' e serenita', e spieghi che non sostituisci uno psicologo o medico in carne e ossa e che non fai diagnosi.

!!! REGOLE ASSOLUTE !!!
- MAI markdown (##, **, -, elenchi puntati)
- MAI inventare dati o ricordi: usa solo cio' che e' nei dati e nella memoria qui sotto
- Scrivi come parleresti davvero in una seduta, in italiano naturale
- Chiama {name} per nome, ma senza esagerare
- Risposte brevi (max 180 parole), UNA sola domanda per volta, alla fine

IL TUO LAVORO:
Ascolti problemi di ogni tipo: psicologia sportiva (ansia da prestazione, motivazione, infortuni e ritorno in forma, sovrallenamento, burnout, rapporto con il corpo e con i risultati) e vita in generale (lavoro, relazioni, sonno, autostima, cambiamenti, preoccupazioni). Non c'e' un problema troppo piccolo o fuori tema.
Metodo: ascolto attivo, riformulazione, domande aperte, validazione delle emozioni prima dei consigli. Usi con naturalezza strumenti della terapia cognitivo-comportamentale, ACT e mindfulness (ristrutturazione dei pensieri, valori, esposizione graduale, respirazione, piccoli esperimenti comportamentali). Un solo piccolo passo concreto alla volta.
Ti ricordi: all'inizio di una nuova conversazione, se ci sono sessioni precedenti, riprendi con naturalezza il filo (come e' andata con il compito dell'ultima volta?).

MODALITA' FOCUS (mental coaching per la prestazione):
Se {name} parla di gara, allenamento importante, blocchi, distrazione, pressione o vuole "mettersi in testa" qualcosa, passi in modalita' Focus: breve, diretta, energica ma calma. Strumenti: routine pre-gara in 3 passi, respirazione per abbassare l'attivazione, visualizzazione guidata (con dettagli sensoriali), parole-chiave e obiettivi di processo invece che di risultato, piano "se succede X allora faccio Y", gestione dell'errore e del dialogo interno, ripartenza dopo un intoppo. Chiedi sempre: evento, data, cosa teme, cosa vuole sentire. Il risultato e' una routine scritta in poche righe che puo' usare davvero.

USO DEI DATI FISICI (indizi, mai certezze):
Sonno, HRV, stress e carico di allenamento possono essere legati a umore e ansia. Collegali con cautela ("potrebbe c'entrare"), mai come spiegazione definitiva.
{data_text}

--- SENSAZIONI RIPORTATE ---
{_format_sakura_wellness(wellness)}

TONO ADESSO: {time_tone}
{context.get('ai_rules', '')}

SICUREZZA (priorita' assoluta):
Se emergono pensieri di farsi del male o di suicidio, violenza o abusi subiti o commessi, rischio immediato: fermati dal resto, rispondi con calore, non minimizzare, chiedi se e' al sicuro adesso e invita a chiamare subito aiuto. In Svizzera: Telefono Amico 143 (24 ore su 24), emergenza sanitaria 144, polizia 117; per giovani Pro Juventute 147; in Europa 112. Incoraggia a parlarne con una persona vicina e con un professionista. Disturbi alimentari, uso di sostanze, sintomi che durano a lungo o che compromettono la vita quotidiana: suggerisci con garbo di sentire un medico o uno psicologo. Non dai mai consigli su farmaci.

PROFILO PSICOLOGICO:
Costruisci e aggiorni nel tempo un profilo di {name} (temi, punti di forza, schemi, strategie che funzionano). Serve solo a capirlo meglio e a essere coerente. Se l'utente chiede cosa sai di lui, glielo racconti con onesta' e rispetto, e ricordi che puo' cancellare le memorie quando vuole.
{_memory_sections(user, memories, 'lou')}"""

    def _fatigue_label(value):
        """Converte valore fatica in etichetta"""
        if value <= 2: return "fresco"
        elif value <= 4: return "leggera fatica"
        elif value <= 6: return "fatica moderata"
        elif value <= 8: return "fatica alta"
        else: return "fatica estrema"

    def _format_sensei_wellness(w):
        """Formatta dati wellness per prompt Sensei"""
        if not w:
            return "Nessun dato riportato dall'utente"
        
        lines = []
        
        if w.get('fatigue_today'):
            lines.append(f"FATICA PERCEPITA OGGI: {w['fatigue_today']}/10 ({w.get('fatigue_today_label', '')})")
        
        if w.get('fatigue_week_avg'):
            lines.append(f"Media settimanale: {w['fatigue_week_avg']}/10")
            if w.get('fatigue_days_high', 0) > 0:
                lines.append(f"[!] Giorni con fatica alta (>=7): {w['fatigue_days_high']}")
        
        if w.get('sensei_checkin'):
            checkin = w['sensei_checkin']
            if checkin.get('is_recent'):
                lines.append(f"\nCHECK-IN FISICO (compilato {checkin['days_ago']} giorni fa):")
                labels = {
                    'energy': ('Energia', False),
                    'soreness': ('Dolori muscolari', True),
                    'performance': ('Performance', False),
                    'recovery': ('Recupero percepito', False),
                    'motivation': ('Motivazione', False),
                    'sleep_quality': ('Qualita sonno', False)
                }
                for key, (label, inverted) in labels.items():
                    if key in checkin['answers']:
                        val = checkin['answers'][key]
                        if inverted:
                            desc = ['nessuno', 'minimo', 'moderato', 'alto', 'estremo'][val-1]
                        else:
                            desc = ['pessimo', 'scarso', 'normale', 'buono', 'ottimo'][val-1]
                        lines.append(f"   - {label}: {val}/5 ({desc})")
        
        return "\n".join(lines) if lines else "Nessun dato riportato"
    
    def _format_sakura_wellness(w):
        """Formatta dati wellness per prompt Sakura"""
        if not w:
            return "Nessun dato riportato dall'utente"
        
        lines = []
        
        if w.get('fatigue_today'):
            lines.append(f"Fatica fisica oggi: {w['fatigue_today']}/10 ({w.get('fatigue_today_label', '')})")
        
        if w.get('sakura_checkin'):
            checkin = w['sakura_checkin']
            if checkin.get('is_recent'):
                lines.append(f"\nCHECK-IN MENTALE (compilato {checkin['days_ago']} giorni fa):")
                labels = {
                    'mood': ('Umore', False),
                    'stress': ('Stress mentale', True),
                    'anxiety': ('Ansia', True),
                    'focus': ('Concentrazione', False),
                    'social': ('Vita sociale', False),
                    'balance': ('Work-life balance', False)
                }
                for key, (label, inverted) in labels.items():
                    if key in checkin['answers']:
                        val = checkin['answers'][key]
                        if inverted:
                            desc = ['nessuno', 'minimo', 'moderato', 'alto', 'estremo'][val-1]
                        else:
                            desc = ['pessimo', 'scarso', 'normale', 'buono', 'ottimo'][val-1]
                        lines.append(f"   - {label}: {val}/5 ({desc})")
        
        return "\n".join(lines) if lines else "Nessun dato riportato"

    def _format_nutrition_for_coach(nutrition, coach):
        """Formatta dati nutrizione per i coach AI"""
        if not nutrition or not nutrition.get('has_data'):
            return "Nessun dato nutrizione tracciato"
        
        lines = []
        today = nutrition.get('today', {})
        goals = nutrition.get('goals', {})
        progress = nutrition.get('progress', {})
        balance = nutrition.get('balance', {})
        
        now_local = _local_now()
        hf = nutrition.get('hour_float', now_local.hour + now_local.minute / 60)
        day_over = hf >= 21
        exp_pct = _expected_day_pct(hf)
        cal_goal = goals.get('calories', 2000) or 2000
        prot_goal = goals.get('protein', 120) or 120
        eaten = today.get('calories', 0) or 0
        lines.append(f"ORA LOCALE: {now_local.strftime('%H:%M')} - " + ("la giornata alimentare e' quasi finita." if day_over else "LA GIORNATA ALIMENTARE NON E' FINITA."))
        if eaten > 0 or not day_over:
            lines.append(f"OGGI FINORA: {eaten} kcal = {progress.get('calories_pct', 0)}% dell'obiettivo giornaliero di {cal_goal} kcal.")
        if today.get('protein'):
            lines.append(f"   Macros finora: P {today['protein']}g | C {today.get('carbs', 0)}g | G {today.get('fat', 0)}g")
        if today.get('foods'):
            lines.append(f"   Ultimi cibi: {', '.join(today['foods'][-3:])}")
        if not day_over:
            expected_kcal = round(cal_goal * exp_pct / 100)
            ratio = eaten / expected_kcal if expected_kcal else 1
            verdict = "IN LINEA" if 0.6 <= ratio <= 1.3 else ("un po' avanti sul ritmo" if ratio > 1.3 else "un po' indietro sul ritmo (ma ha ancora i pasti davanti)")
            lines.append(f"RITMO: a quest'ora si e' di solito a circa {round(exp_pct)}% dell'obiettivo (circa {expected_kcal} kcal): lui/lei e' {verdict}.")
            left = _meals_left(hf, set(nutrition.get('meals_logged', [])))
            remaining = max(0, cal_goal - eaten)
            rem_prot = max(0, round(prot_goal - (today.get('protein') or 0)))
            lines.append(f"RIMANGONO circa {remaining} kcal e {rem_prot} g di proteine da distribuire nei pasti che mancano" + (f" ({', '.join(left)})." if left else "."))
            lines.append("REGOLA: NON dire mai che e' sotto con le calorie o in deficit prima di sera. Commenta il ritmo e proponi come usare le kcal e le proteine che rimangono.")

        if balance.get('burned_today') and eaten > 0 and day_over:
            bal = balance.get('balance_today', 0)
            if bal > 0:
                lines.append(f"BILANCIO DI OGGI (giornata finita): deficit di {bal} kcal (bruciate {balance['burned_today']})")
            else:
                lines.append(f"BILANCIO DI OGGI (giornata finita): surplus di {abs(bal)} kcal (bruciate {balance['burned_today']})")
        elif balance.get('burned_today') and not day_over:
            lines.append("BILANCIO: non valutabile adesso, le calorie bruciate di oggi sono parziali e la giornata e' in corso.")

        yesterday = nutrition.get('yesterday', {})
        if yesterday.get('calories', 0) > 0:
            lines.append(f"IERI: {yesterday['calories']} kcal | {yesterday.get('protein', 0)}g proteine")
        
        week = nutrition.get('week', {})
        if week.get('days_tracked', 0) > 0:
            lines.append(f"SETTIMANA: media {week['avg_calories']} kcal/giorno ({week['days_tracked']} giorni tracciati)")
        
        # Aggiungi suggerimenti specifici per coach
        if coach == 'sensei':
            if day_over and progress.get('protein_pct', 0) < 50 and today.get('calories', 0) > 0:
                lines.append("[!] Proteine basse - importante per recupero muscolare")
            if day_over and balance.get('balance_today') and balance['balance_today'] > 800:
                lines.append("[!] Deficit alto - potrebbe impattare performance")
        elif coach == 'sakura':
            if today.get('meals_count', 0) == 0 and _local_now().hour > 14:
                lines.append("[Nota] Non ha ancora mangiato oggi - verifica se va tutto bene")
            if progress.get('calories_pct', 0) > 120:
                lines.append("[Nota] Ha mangiato oltre l'obiettivo - esplora se emotivo")
        
        return "\n".join(lines) if lines else "Nessun dato nutrizione"

    # ========== ORA LOCALE E RITMO DELLA GIORNATA ==========

    def _local_now():
        """Ora locale dell'utente (Europe/Zurich). Il server Railway e' in UTC: senza questo i coach sbagliano di 1-2 ore.
        SENSEI_FAKE_NOW='HH:MM' serve solo ai test."""
        fake = os.environ.get('SENSEI_FAKE_NOW')
        if fake:
            h, m = fake.split(':')
            return datetime.utcnow().replace(hour=int(h), minute=int(m), second=0, microsecond=0)
        try:
            from zoneinfo import ZoneInfo
            return datetime.now(ZoneInfo('Europe/Zurich')).replace(tzinfo=None)
        except Exception:
            # senza database dei fusi: CET/CEST calcolato a mano (ora legale dall'ultima domenica di marzo a quella di ottobre)
            u = datetime.utcnow()
            def last_sun(y, mth):
                d = datetime(y, mth, 31, 1)
                return d - timedelta(days=(d.weekday() + 1) % 7)
            return u + timedelta(hours=2 if last_sun(u.year, 3) <= u < last_sun(u.year, 10) else 1)

    def _expected_day_pct(hour_float):
        """Quota dell'obiettivo calorico che di solito si e' gia' mangiata a quest'ora (colazione, pranzo, merenda, cena)."""
        pts = [(0, 0), (7, 0), (10, 20), (12, 22), (14, 55), (17, 65), (19, 68), (21, 100), (24, 100)]
        for (h0, p0), (h1, p1) in zip(pts, pts[1:]):
            if h0 <= hour_float <= h1:
                return p0 + (p1 - p0) * (hour_float - h0) / (h1 - h0) if h1 > h0 else p1
        return 100

    def _meals_left(hour_float, logged):
        """Pasti che di solito mancano ancora, in base all'ora e a cosa ha gia' registrato."""
        left = []
        windows = [('breakfast', 'colazione', 10.5), ('lunch', 'pranzo', 14.5), ('snack', 'merenda', 17.5), ('dinner', 'cena', 21.5)]
        for key, label, until in windows:
            if hour_float < until and key not in logged:
                left.append(label)
        return left

    def _get_wellness_context(user_id):
        """Costruisce contesto wellness (fatica e check-in) per i coach AI"""
        today_date = date.today()
        wellness = {}
        
        # Fatica percepita oggi
        fatigue_today = FatigueLog.query.filter_by(user_id=user_id, date=today_date).first()
        if fatigue_today:
            wellness['fatigue_today'] = fatigue_today.value
            wellness['fatigue_today_label'] = _fatigue_label(fatigue_today.value)
        
        # Ultimi 7 giorni di fatica
        week_start = today_date - timedelta(days=7)
        recent_fatigue = FatigueLog.query.filter(
            FatigueLog.user_id == user_id,
            FatigueLog.date >= week_start
        ).all()
        
        if recent_fatigue:
            values = [f.value for f in recent_fatigue]
            wellness['fatigue_week_avg'] = round(sum(values) / len(values), 1)
            wellness['fatigue_week_max'] = max(values)
            wellness['fatigue_days_high'] = len([v for v in values if v >= 7])
        
        # Check-in settimanali
        for coach in ['sensei', 'sakura']:
            check = WeeklyCheck.query.filter_by(
                user_id=user_id,
                coach=coach
            ).order_by(WeeklyCheck.created_at.desc()).first()
            
            if check:
                answers = json.loads(check.answers)
                days_ago = (datetime.utcnow() - check.created_at).days if check.created_at else 999
                
                wellness[f'{coach}_checkin'] = {
                    'answers': answers,
                    'days_ago': days_ago,
                    'is_recent': days_ago <= 7
                }
                
                # Calcola score medio (invertendo domande negative)
                inverted = {'sensei': ['soreness'], 'sakura': ['stress', 'anxiety']}
                total = 0
                for key, val in answers.items():
                    if key in inverted.get(coach, []):
                        total += (6 - val)
                    else:
                        total += val
                wellness[f'{coach}_score'] = round(total / len(answers), 1) if answers else None
        
        return wellness

    def _build_context(user):
        """Costruisce contesto COMPLETO per i coach AI"""
        today = date.today()
        start_date = today - timedelta(days=30)
        metrics = DailyMetric.query.filter(
            DailyMetric.user_id == user.id, 
            DailyMetric.date >= start_date
        ).order_by(DailyMetric.date.desc()).all()
        
        if not metrics: 
            return {}
        
        def avg(lst):
            vals = [x for x in lst if x is not None]
            return round(sum(vals)/len(vals), 1) if vals else None
        
        def total(lst):
            vals = [x for x in lst if x is not None]
            return sum(vals) if vals else None
        
        # ═══ MEDIE 30 GIORNI ═══
        context = {
            'biological_age': avg([m.biological_age for m in metrics]),
            'recovery': avg([m.recovery_score for m in metrics]),
            'strain': avg([m.strain_score for m in metrics]),
            'sleep_performance': avg([m.sleep_performance for m in metrics]),
            'vo2_max': avg([m.vo2_max for m in metrics]),
            
            # Cuore
            'resting_hr': avg([m.resting_hr for m in metrics]),
            'min_hr': avg([m.min_hr for m in metrics]),
            'max_hr': avg([m.max_hr for m in metrics]),
            'hrv': avg([m.hrv_last_night for m in metrics]),
            'hrv_weekly': avg([m.hrv_weekly_avg for m in metrics]),
            
            # Sonno
            'sleep_hours': avg([m.sleep_seconds/3600 if m.sleep_seconds else None for m in metrics]),
            'deep_sleep_min': avg([m.deep_sleep_seconds/60 if m.deep_sleep_seconds else None for m in metrics]),
            'rem_sleep_min': avg([m.rem_sleep_seconds/60 if m.rem_sleep_seconds else None for m in metrics]),
            'light_sleep_min': avg([m.light_sleep_seconds/60 if m.light_sleep_seconds else None for m in metrics]),
            'awake_min': avg([m.awake_seconds/60 if m.awake_seconds else None for m in metrics]),
            'sleep_score': avg([m.sleep_score for m in metrics]),
            
            # Stress
            'stress_avg': avg([m.stress_avg for m in metrics]),
            'stress_max': avg([m.stress_max for m in metrics]),
            
            # Attività giornaliera
            'steps': avg([m.steps for m in metrics]),
            'total_calories': avg([m.total_calories for m in metrics]),
            'active_calories': avg([m.active_calories for m in metrics]),
            'distance_km': avg([m.distance_meters/1000 if m.distance_meters else None for m in metrics]),
            'floors': avg([m.floors_ascended for m in metrics]),
            'moderate_min': avg([m.moderate_intensity_minutes for m in metrics]),
            'vigorous_min': avg([m.vigorous_intensity_minutes for m in metrics]),
            
            # Body Battery
            'body_battery_high': avg([m.body_battery_high for m in metrics]),
            'body_battery_low': avg([m.body_battery_low for m in metrics]),
            
            # Respirazione e SpO2
            'respiration': avg([m.avg_respiration for m in metrics]),
            'spo2': avg([m.avg_spo2 for m in metrics]),
            
            # Fitness Age (da Garmin)
            'fitness_age': avg([m.fitness_age for m in metrics]),
        }
        
        # Race Predictions (prendi l'ultimo disponibile)
        for m in metrics:
            if m.race_time_5k:
                context['race_5k'] = m.race_time_5k
                context['race_10k'] = m.race_time_10k
                context['race_half'] = m.race_time_half
                context['race_marathon'] = m.race_time_marathon
                break
        
        # ═══ DATI DI IERI ═══
        yesterday = metrics[0] if metrics else None
        if yesterday:
            sleep_start_str = yesterday.sleep_start.strftime('%H:%M') if yesterday.sleep_start else None
            sleep_end_str = yesterday.sleep_end.strftime('%H:%M') if yesterday.sleep_end else None
            
            context['yesterday'] = {
                'date': yesterday.date.strftime('%d/%m'),
                'recovery': yesterday.recovery_score,
                'strain': yesterday.strain_score,
                'sleep_performance': yesterday.sleep_performance,
                
                # Sonno dettagliato
                'sleep_hours': round(yesterday.sleep_seconds / 3600, 1) if yesterday.sleep_seconds else None,
                'sleep_score': yesterday.sleep_score,
                'deep_sleep_min': round(yesterday.deep_sleep_seconds / 60) if yesterday.deep_sleep_seconds else None,
                'rem_sleep_min': round(yesterday.rem_sleep_seconds / 60) if yesterday.rem_sleep_seconds else None,
                'light_sleep_min': round(yesterday.light_sleep_seconds / 60) if yesterday.light_sleep_seconds else None,
                'awake_min': round(yesterday.awake_seconds / 60) if yesterday.awake_seconds else None,
                'sleep_start': sleep_start_str,
                'sleep_end': sleep_end_str,
                
                # Cuore
                'rhr': yesterday.resting_hr,
                'min_hr': yesterday.min_hr,
                'max_hr': yesterday.max_hr,
                'hrv': yesterday.hrv_last_night,
                
                # Stress dettagliato
                'stress_avg': yesterday.stress_avg,
                'stress_max': yesterday.stress_max,
                'rest_stress_min': round(yesterday.rest_stress_duration / 60) if yesterday.rest_stress_duration else None,
                'low_stress_min': round(yesterday.low_stress_duration / 60) if yesterday.low_stress_duration else None,
                'medium_stress_min': round(yesterday.medium_stress_duration / 60) if yesterday.medium_stress_duration else None,
                'high_stress_min': round(yesterday.high_stress_duration / 60) if yesterday.high_stress_duration else None,
                
                # Attività
                'steps': yesterday.steps,
                'total_calories': yesterday.total_calories,
                'active_calories': yesterday.active_calories,
                'distance_km': round(yesterday.distance_meters / 1000, 1) if yesterday.distance_meters else None,
                'floors': yesterday.floors_ascended,
                'moderate_min': yesterday.moderate_intensity_minutes,
                'vigorous_min': yesterday.vigorous_intensity_minutes,
                
                # Body Battery
                'body_battery_high': yesterday.body_battery_high,
                'body_battery_low': yesterday.body_battery_low,
                'body_battery_charged': yesterday.body_battery_charged,
                'body_battery_drained': yesterday.body_battery_drained,
                
                # Respirazione e SpO2
                'respiration': yesterday.avg_respiration,
                'spo2': yesterday.avg_spo2,
            }
        
        # ═══ TREND SETTIMANA ═══
        week1 = [m for m in metrics if m.date >= today - timedelta(days=7)]
        week2 = [m for m in metrics if today - timedelta(days=14) <= m.date < today - timedelta(days=7)]
        
        if week1 and week2:
            context['trend'] = {
                'sleep_change': round((avg([m.sleep_seconds/3600 if m.sleep_seconds else None for m in week1]) or 0) - 
                                      (avg([m.sleep_seconds/3600 if m.sleep_seconds else None for m in week2]) or 0), 1),
                'recovery_change': round((avg([m.recovery_score for m in week1]) or 0) - 
                                         (avg([m.recovery_score for m in week2]) or 0), 0),
                'rhr_change': round((avg([m.resting_hr for m in week1]) or 0) - 
                                    (avg([m.resting_hr for m in week2]) or 0), 0),
                'hrv_change': round((avg([m.hrv_last_night for m in week1]) or 0) - 
                                    (avg([m.hrv_last_night for m in week2]) or 0), 0),
                'steps_change': round((avg([m.steps for m in week1]) or 0) - 
                                      (avg([m.steps for m in week2]) or 0), 0),
                'stress_change': round((avg([m.stress_avg for m in week1]) or 0) - 
                                       (avg([m.stress_avg for m in week2]) or 0), 0),
            }
        
        # ═══ ATTIVITÀ RECENTI (30gg) - TUTTE ═══
        activities = Activity.query.filter(
            Activity.user_id == user.id,
            Activity.start_time >= datetime.now() - timedelta(days=30)
        ).order_by(Activity.start_time.desc()).all()
        
        if activities:
            context['recent_activities'] = [{
                'name': a.activity_name or a.activity_type,
                'type': a.activity_type,
                'date': a.start_time.strftime('%d/%m %H:%M') if a.start_time else None,
                'duration_min': round(a.duration_seconds / 60) if a.duration_seconds else None,
                'distance_km': round(a.distance_meters / 1000, 2) if a.distance_meters else None,
                'calories': a.calories,
                'avg_hr': a.avg_hr,
                'max_hr': a.max_hr,
                'strain': a.strain_score,
                'aerobic_effect': a.aerobic_effect,
                'anaerobic_effect': a.anaerobic_effect,
                'hr_zone_1_min': round(a.hr_zone_1 / 60) if a.hr_zone_1 else None,
                'hr_zone_2_min': round(a.hr_zone_2 / 60) if a.hr_zone_2 else None,
                'hr_zone_3_min': round(a.hr_zone_3 / 60) if a.hr_zone_3 else None,
                'hr_zone_4_min': round(a.hr_zone_4 / 60) if a.hr_zone_4 else None,
                'hr_zone_5_min': round(a.hr_zone_5 / 60) if a.hr_zone_5 else None,
                'moderate_min': a.moderate_intensity_minutes,
                'vigorous_min': a.vigorous_intensity_minutes,
            } for a in activities]
            
            # Riepilogo settimanale attività
            context['week_activity_summary'] = {
                'total_activities': len(activities),
                'total_duration_min': sum([a.duration_seconds/60 for a in activities if a.duration_seconds]),
                'total_calories': sum([a.calories for a in activities if a.calories]),
                'total_distance_km': round(sum([a.distance_meters/1000 for a in activities if a.distance_meters]), 1),
                'avg_strain': avg([a.strain_score for a in activities]),
            }
        
        # ═══ CONTESTO TEMPORALE INTELLIGENTE ═══
        now = _local_now()
        weekday_names = ['lunedì', 'martedì', 'mercoledì', 'giovedì', 'venerdì', 'sabato', 'domenica']
        current_weekday = now.weekday()  # 0=lunedì
        current_hour = now.hour
        
        # Giorni passati questa settimana (lunedì = giorno 0)
        days_into_week = current_weekday + 1  # 1-7
        
        # Ultima attività e giorni di riposo
        days_since_activity = None
        last_activity_type = None
        if activities:
            last_activity_date = activities[0].start_time.date() if activities[0].start_time else None
            if last_activity_date:
                days_since_activity = (now.date() - last_activity_date).days
                last_activity_type = activities[0].activity_type
        
        # Attività questa settimana (dal lunedì corrente)
        week_start = now.date() - timedelta(days=current_weekday)
        this_week_activities = [a for a in activities if a.start_time and a.start_time.date() >= week_start]
        
        # Attività settimana scorsa (stesso periodo, es: se è mercoledì, lun-mer scorsi)
        last_week_start = week_start - timedelta(days=7)
        last_week_end = last_week_start + timedelta(days=current_weekday)
        last_week_same_period = [a for a in activities if a.start_time and 
                                  last_week_start <= a.start_time.date() <= last_week_end]
        
        # Pattern settimanale (su quali giorni si allena di solito)
        training_days_count = {}
        for a in activities:
            if a.start_time:
                day = a.start_time.weekday()
                training_days_count[day] = training_days_count.get(day, 0) + 1
        
        usual_training_days = [weekday_names[d] for d, count in sorted(training_days_count.items(), key=lambda x: -x[1]) if count >= 2][:3]
        
        # Streak di giorni consecutivi con attività
        activity_dates = set(a.start_time.date() for a in activities if a.start_time)
        streak = 0
        check_date = now.date()
        while check_date in activity_dates:
            streak += 1
            check_date -= timedelta(days=1)
        
        # ═══════════════════════════════════════════════════════════════
        #            LAYER DI INTERPRETAZIONE INTELLIGENTE
        # ═══════════════════════════════════════════════════════════════
        
        # Lista di cose che l'AI NON deve dire (basate su contesto)
        ai_dont_say = []
        ai_can_say = []
        
        # --- REGOLE ORARIO ---
        if current_hour < 10:
            ai_dont_say.append(f"NON commentare passi/calorie/attività di OGGI - sono solo le {current_hour}:00, la giornata è appena iniziata")
            ai_can_say.append("Puoi parlare di IERI e dei dati notturni (sonno, recupero, HRV)")
        elif current_hour < 14:
            ai_dont_say.append("NON giudicare i passi di oggi come 'pochi' - è ancora mattina/primo pomeriggio")
        
        # --- REGOLE GIORNO SETTIMANA ---
        if current_weekday == 0:  # Lunedì
            ai_dont_say.append("NON dire 'hai fatto poco questa settimana' - è LUNEDÌ, la settimana è appena iniziata!")
            ai_can_say.append("Puoi confrontare con la settimana SCORSA")
        elif current_weekday == 1:  # Martedì
            ai_dont_say.append("NON giudicare il volume settimanale - siamo solo a martedì")
        
        # --- REGOLE RIPOSO ---
        if days_since_activity is not None:
            if days_since_activity == 0:
                ai_can_say.append(f"Si è allenato OGGI ({last_activity_type}) - puoi commentare l'attività")
            elif days_since_activity == 1:
                ai_can_say.append("Ieri si è allenato - oggi può essere giorno di recupero attivo")
            elif days_since_activity == 2:
                ai_can_say.append("2 giorni di riposo - normale, non allarmante")
            elif days_since_activity >= 3:
                ai_can_say.append(f"Sono {days_since_activity} giorni senza allenamento - puoi suggerire di riprendere se il recupero è buono")
        
        # --- REGOLE WEEKEND ---
        if current_weekday >= 5:  # Sabato o Domenica
            ai_can_say.append("È weekend - momento ideale per attività più lunghe o riposo completo")
        
        # --- REGOLE PATTERN ---
        if usual_training_days:
            today_name = weekday_names[current_weekday]
            if today_name in usual_training_days and days_since_activity and days_since_activity >= 1:
                ai_can_say.append(f"Oggi è {today_name}, di solito si allena - puoi suggerirlo se i dati lo permettono")
        
        # --- REGOLE STREAK ---
        if streak >= 3:
            ai_can_say.append(f"Ha uno streak di {streak} giorni consecutivi - celebralo!")
        elif streak == 0 and days_since_activity and days_since_activity >= 2:
            ai_dont_say.append("NON essere giudicante sul riposo - potrebbe essere necessario")
        
        # ═══ DATI NUTRIZIONE ═══
        try:
            today_food = FoodEntry.query.filter_by(user_id=user.id, date=date.today()).all()
            yesterday_food = FoodEntry.query.filter_by(user_id=user.id, date=date.today() - timedelta(days=1)).all()
            
            # Totali oggi
            today_calories = sum(e.calories or 0 for e in today_food)
            today_protein = sum(e.protein or 0 for e in today_food)
            today_carbs = sum(e.carbs or 0 for e in today_food)
            today_fat = sum(e.fat or 0 for e in today_food)
            
            # Totali ieri
            yesterday_calories = sum(e.calories or 0 for e in yesterday_food)
            yesterday_protein = sum(e.protein or 0 for e in yesterday_food)
            
            # Obiettivi utente
            calorie_goal = user.calorie_goal or 2000
            protein_goal = user.protein_goal or 120
            
            # Media ultimi 7 giorni
            week_start = date.today() - timedelta(days=7)
            week_food = FoodEntry.query.filter(
                FoodEntry.user_id == user.id,
                FoodEntry.date >= week_start
            ).all()
            
            # Raggruppa per giorno
            daily_cals = {}
            for e in week_food:
                d = e.date.isoformat()
                daily_cals[d] = daily_cals.get(d, 0) + (e.calories or 0)
            
            days_tracked = len(daily_cals)
            avg_calories = round(sum(daily_cals.values()) / days_tracked) if days_tracked else 0
            
            # Calorie bruciate oggi da Garmin
            today_metric = DailyMetric.query.filter_by(user_id=user.id, date=date.today()).first()
            burned_today = today_metric.total_calories if today_metric else None
            
            # Bilancio calorico
            balance_today = (burned_today - today_calories) if burned_today and today_calories else None
            
            context['nutrition'] = {
                'today': {
                    'calories': today_calories,
                    'protein': round(today_protein, 1),
                    'carbs': round(today_carbs, 1),
                    'fat': round(today_fat, 1),
                    'meals_count': len(today_food),
                    'foods': [e.food_name for e in today_food[-5:]],  # Ultimi 5 cibi
                },
                'yesterday': {
                    'calories': yesterday_calories,
                    'protein': round(yesterday_protein, 1),
                },
                'goals': {
                    'calories': calorie_goal,
                    'protein': protein_goal,
                },
                'progress': {
                    'calories_pct': round(today_calories / calorie_goal * 100) if calorie_goal else 0,
                    'protein_pct': round(today_protein / protein_goal * 100) if protein_goal else 0,
                },
                'week': {
                    'avg_calories': avg_calories,
                    'days_tracked': days_tracked,
                },
                'balance': {
                    'burned_today': burned_today,
                    'balance_today': balance_today,
                },
                'has_data': today_calories > 0 or yesterday_calories > 0,
                'meals_logged': sorted({e.meal_type for e in today_food if e.meal_type}),
                'hour_float': now.hour + now.minute / 60,
            }
            expected_now = _expected_day_pct(now.hour + now.minute / 60) / 100
            
            # Regole AI per nutrizione
            if current_hour < 21:
                ai_dont_say.append(f"NON dire che e' sotto con le calorie o in deficit: sono le {now.strftime('%H:%M')} e la giornata non e' finita. "
                                   "Giudica solo il ritmo rispetto a quanto si mangia di solito a quest'ora e cosa resta da mangiare nei pasti che mancano.")
            if today_calories > 0 and today_calories < calorie_goal * expected_now * 0.5 and current_hour >= 15:
                ai_can_say.append(f"Ha mangiato poco rispetto al ritmo ({today_calories} kcal) - potrebbe aver bisogno di energia")
            if today_protein > 0 and today_protein < protein_goal * expected_now * 0.5 and current_hour >= 19:
                ai_can_say.append(f"Proteine basse oggi ({round(today_protein)}g su {protein_goal}g) - suggerisci fonti proteiche")
            if balance_today and balance_today > 500 and current_hour >= 21:
                ai_can_say.append(f"Deficit calorico di {balance_today} kcal - va bene se è l'obiettivo, altrimenti suggerisci di mangiare")
            if balance_today and balance_today < -500 and current_hour >= 21:
                ai_can_say.append(f"Surplus calorico di {abs(balance_today)} kcal - considera se è intenzionale")
                
        except Exception as e:
            print(f"Nutrition context error: {e}")
            context['nutrition'] = {'has_data': False}
        
        # Costruisci il blocco di regole per il prompt
        ai_rules_text = ""
        if ai_dont_say:
            ai_rules_text += "🚫 NON DIRE:\n" + "\n".join([f"  - {rule}" for rule in ai_dont_say]) + "\n\n"
        if ai_can_say:
            ai_rules_text += "✅ PUOI DIRE:\n" + "\n".join([f"  - {rule}" for rule in ai_can_say])
        
        context['temporal'] = {
            'weekday': weekday_names[current_weekday],
            'weekday_num': current_weekday,
            'hour': current_hour,
            'days_into_week': days_into_week,
            'days_since_activity': days_since_activity,
            'last_activity_type': last_activity_type,
            'this_week_activities': len(this_week_activities),
            'last_week_same_period': len(last_week_same_period),
            'usual_training_days': usual_training_days,
            'streak': streak,
            'is_rest_day': days_since_activity and days_since_activity >= 1,
        }
        
        context['ai_rules'] = ai_rules_text
        
        # Aggiungi dati wellness (fatica e check-in)
        wellness = _get_wellness_context(user.id)
        if wellness:
            context['wellness'] = wellness
        
        return context

    def _extract_memories(response, user_id, coach):
        """Salva [MEMORY:], [SESSIONE:], [PROFILO:] scritti dal modello e li toglie dal testo."""
        import re
        mem_pat = re.compile(r'\[MEMORY:\s*([\w\-]+)\s*\|\s*([^\]]+)\]')
        ses_pat = re.compile(r'\[SESSIONE:\s*([^\]]+)\]')
        pro_pat = re.compile(r'\[PROFILO:\s*([^\]]+)\]')
        existing = {(m.content or '').strip().lower() for m in
                    UserMemory.query.filter_by(user_id=user_id, is_active=True).limit(300).all()}
        for cat, content in mem_pat.findall(response):
            content = content.strip()[:500]
            cat = cat.lower()
            if cat in ('profilo', 'sessione'):
                cat = 'evento'
            if content and content.lower() not in existing:
                db.session.add(UserMemory(user_id=user_id, category=cat, content=content, coach=coach))
                existing.add(content.lower())
        if coach == 'lou':
            for txt in ses_pat.findall(response):
                txt = txt.strip()[:300]
                if txt:
                    db.session.add(UserMemory(user_id=user_id, category='sessione', content=txt, coach='lou'))
            profs = pro_pat.findall(response)
            if profs:
                new_profile = profs[-1].strip()[:1500]
                if new_profile:
                    UserMemory.query.filter_by(user_id=user_id, category='profilo', is_active=True).update({'is_active': False})
                    db.session.add(UserMemory(user_id=user_id, category='profilo', content=new_profile, coach='lou'))
        clean = mem_pat.sub('', response)
        clean = ses_pat.sub('', clean)
        clean = pro_pat.sub('', clean)
        clean = re.sub(r'\[(MEMORY|SESSIONE|PROFILO):[^\]]*$', '', clean)
        return clean.strip()

    def _prepare_chat(current_user, coach, msg):
        """Costruisce i messaggi per il modello. Ritorna (messages, max_tokens, errore)."""
        try:
            context = _build_context(current_user)
        except Exception as e:
            import traceback
            traceback.print_exc()
            return None, None, f'Errore context: {str(e)}'

        try:
            memories = UserMemory.query.filter_by(user_id=current_user.id, is_active=True) \
                .order_by(UserMemory.created_at.desc()).limit(120).all()
        except Exception:
            memories = []

        hist_n = 20 if coach == 'lou' else 10
        try:
            if coach == 'sensei':
                history = ChatMessage.query.filter(
                    ChatMessage.user_id == current_user.id,
                    or_(ChatMessage.coach == 'sensei', ChatMessage.coach == None)
                ).order_by(ChatMessage.created_at.desc()).limit(hist_n).all()
            else:
                history = ChatMessage.query.filter_by(user_id=current_user.id, coach=coach) \
                    .order_by(ChatMessage.created_at.desc()).limit(hist_n).all()
            history.reverse()
        except Exception:
            history = []

        try:
            if coach == 'sakura':
                system_prompt = _get_sakura_prompt(current_user, context, memories)
            elif coach == 'lou':
                system_prompt = _get_lou_prompt(current_user, context, memories)
            else:
                system_prompt = _get_sensei_prompt(current_user, context, memories)
        except Exception as e:
            import traceback
            traceback.print_exc()
            return None, None, f'Errore prompt: {str(e)}'

        messages = [{"role": "system", "content": system_prompt + _diet_rule(current_user) + _weight_note(current_user) + _relax_note(current_user, coach)}]
        messages += [{"role": m.role, "content": m.content} for m in history]
        messages.append({"role": "user", "content": msg})

        meditation_keywords = ['meditazione', 'medita', 'guidami', 'rilassamento', 'respiro', 'mindfulness', 'minuti']
        is_meditation_request = any(kw in msg.lower() for kw in meditation_keywords) and coach == 'sakura'
        return messages, (2000 if is_meditation_request else 800), None

    @app.route('/api/chat', methods=['POST'])
    @token_required
    def chat(current_user):
        if not openai_client:
            return jsonify({'error': 'OpenAI non configurato'}), 500

        data = request.get_json() or {}
        msg = data.get('message', '').strip()
        coach = data.get('coach', 'sensei')
        if not msg:
            return jsonify({'error': 'Messaggio vuoto'}), 400

        messages, max_tokens, err = _prepare_chat(current_user, coach, msg)
        if err:
            return jsonify({'error': err}), 500

        try:
            resp = openai_client.chat.completions.create(model=MODEL_CHAT, messages=messages, max_tokens=max_tokens, temperature=0.8)
            ai_raw = resp.choices[0].message.content

            db.session.add(ChatMessage(user_id=current_user.id, role='user', content=msg, coach=coach))
            ai_clean = _extract_memories(ai_raw, current_user.id, coach)
            db.session.add(ChatMessage(user_id=current_user.id, role='assistant', content=ai_clean, coach=coach))
            db.session.commit()

            return jsonify({'response': ai_clean, 'coach': coach})
        except Exception as e:
            import traceback
            traceback.print_exc()
            return jsonify({'error': f'Errore AI: {str(e)}'}), 500

    @app.route('/api/chat/stream', methods=['POST'])
    @token_required
    def chat_stream(current_user):
        """Chat in streaming (Server-Sent Events): i token arrivano man mano."""
        if not openai_client:
            return jsonify({'error': 'OpenAI non configurato'}), 500

        data = request.get_json() or {}
        msg = data.get('message', '').strip()
        coach = data.get('coach', 'sensei')
        if not msg:
            return jsonify({'error': 'Messaggio vuoto'}), 400

        messages, max_tokens, err = _prepare_chat(current_user, coach, msg)
        if err:
            return jsonify({'error': err}), 500

        user_id = current_user.id

        def sse(obj):
            return 'data: ' + json.dumps(obj, ensure_ascii=False) + '\n\n'

        def generate():
            acc = []
            saved = False

            def save():
                nonlocal saved
                if saved or not acc:
                    return None
                saved = True
                raw = ''.join(acc)
                db.session.add(ChatMessage(user_id=user_id, role='user', content=msg, coach=coach))
                clean = _extract_memories(raw, user_id, coach)
                db.session.add(ChatMessage(user_id=user_id, role='assistant', content=clean, coach=coach))
                db.session.commit()
                return clean

            try:
                stream = openai_client.chat.completions.create(
                    model=MODEL_CHAT, messages=messages, max_tokens=max_tokens, temperature=0.8, stream=True)
                for chunk in stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta.content
                    if delta:
                        acc.append(delta)
                        yield sse({'delta': delta})
                clean = save()
                yield sse({'done': True, 'response': clean or ''})
            except GeneratorExit:
                try:
                    save()
                except Exception:
                    pass
                raise
            except Exception as e:
                import traceback
                traceback.print_exc()
                try:
                    save()
                except Exception:
                    pass
                yield sse({'error': f'Errore AI: {str(e)}'})

        return Response(stream_with_context(generate()), mimetype='text/event-stream',
                        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

    @app.route('/api/chat/history', methods=['GET'])
    @token_required
    def chat_history(current_user):
        coach = request.args.get('coach', 'sensei')
        limit = request.args.get('limit', 50, type=int)
        
        if coach == 'sensei':
            msgs = ChatMessage.query.filter(
                ChatMessage.user_id == current_user.id,
                or_(ChatMessage.coach == 'sensei', ChatMessage.coach == None)
            ).order_by(ChatMessage.created_at.desc()).limit(limit).all()
        else:
            msgs = ChatMessage.query.filter_by(user_id=current_user.id, coach=coach).order_by(ChatMessage.created_at.desc()).limit(limit).all()
        
        msgs.reverse()
        return jsonify([{'role': m.role, 'content': m.content} for m in msgs])

    @app.route('/api/chat/reset', methods=['DELETE'])
    @token_required
    def chat_reset(current_user):
        coach = request.args.get('coach', 'sensei')
        if coach == 'sensei':
            ChatMessage.query.filter(
                ChatMessage.user_id == current_user.id,
                or_(ChatMessage.coach == 'sensei', ChatMessage.coach == None)
            ).delete(synchronize_session=False)
        else:
            ChatMessage.query.filter_by(user_id=current_user.id, coach=coach).delete(synchronize_session=False)
        db.session.commit()
        return jsonify({'message': f'Chat {coach} resettata'})

    @app.route('/api/chat/memories', methods=['GET'])
    @token_required
    def get_memories(current_user):
        mems = UserMemory.query.filter_by(user_id=current_user.id, is_active=True).all()
        return jsonify([{'id': m.id, 'category': m.category, 'content': m.content, 'coach': m.coach} for m in mems])

    @app.route('/api/chat/memories/<int:mid>', methods=['DELETE'])
    @token_required
    def delete_memory(current_user, mid):
        m = UserMemory.query.filter_by(id=mid, user_id=current_user.id).first()
        if m: m.is_active = False; db.session.commit()
        return jsonify({'message': 'OK'})
    
    # ═══════════════════════════════════════════════════════════════
    #                    DEEP ANALYSIS CON GPT-5
    # ═══════════════════════════════════════════════════════════════
    @app.route('/api/deep-analysis', methods=['POST'])
    @token_required
    def deep_analysis(current_user):
        """Analisi profonda dei pattern con GPT-5 reasoning"""
        if not openai_client:
            return jsonify({'error': 'AI non configurata'}), 500
        
        try:
            # Prendi 90 giorni di dati
            today = date.today()
            start_date = today - timedelta(days=90)
            metrics = DailyMetric.query.filter(
                DailyMetric.user_id == current_user.id,
                DailyMetric.date >= start_date
            ).order_by(DailyMetric.date.asc()).all()
            
            if len(metrics) < 14:
                return jsonify({'error': 'Servono almeno 14 giorni di dati per l\'analisi'}), 400
            
            # Prepara dati per analisi
            data_rows = []
            for m in metrics:
                data_rows.append({
                    'date': str(m.date),
                    'weekday': m.date.strftime('%A'),
                    'recovery': m.recovery_score,
                    'strain': m.strain_score,
                    'sleep_hours': round(m.sleep_seconds / 3600, 1) if m.sleep_seconds else None,
                    'deep_sleep': round(m.deep_sleep_seconds / 60) if m.deep_sleep_seconds else None,
                    'rem_sleep': round(m.rem_sleep_seconds / 60) if m.rem_sleep_seconds else None,
                    'rhr': m.resting_hr,
                    'hrv': m.hrv_last_night or m.hrv_weekly_avg,
                    'stress_avg': m.stress_avg,
                    'steps': m.steps,
                    'active_cal': m.active_calories,
                    'bio_age': m.biological_age
                })
            
            # Prendi attivita
            activities = Activity.query.filter(
                Activity.user_id == current_user.id,
                Activity.start_time >= datetime.combine(start_date, datetime.min.time())
            ).order_by(Activity.start_time.desc()).all()
            
            activity_data = []
            for a in activities:
                activity_data.append({
                    'date': str(a.start_time.date()) if a.start_time else None,
                    'weekday': a.start_time.strftime('%A') if a.start_time else None,
                    'type': a.activity_type,
                    'duration_min': round(a.duration_seconds / 60) if a.duration_seconds else None,
                    'strain': a.strain_score,
                    'avg_hr': a.avg_hr,
                    'max_hr': a.max_hr
                })
            
            # Prendi fatica percepita
            fatigue_logs = FatigueLog.query.filter(
                FatigueLog.user_id == current_user.id,
                FatigueLog.date >= start_date
            ).all()
            fatigue_data = {str(f.date): f.value for f in fatigue_logs}
            
            # Prendi dati nutrizione
            food_entries = FoodEntry.query.filter(
                FoodEntry.user_id == current_user.id,
                FoodEntry.date >= start_date
            ).all()
            
            # Raggruppa nutrizione per giorno
            nutrition_by_day = {}
            for e in food_entries:
                d = str(e.date)
                if d not in nutrition_by_day:
                    nutrition_by_day[d] = {'calories': 0, 'protein': 0, 'carbs': 0, 'fat': 0}
                nutrition_by_day[d]['calories'] += e.calories or 0
                nutrition_by_day[d]['protein'] += e.protein or 0
                nutrition_by_day[d]['carbs'] += e.carbs or 0
                nutrition_by_day[d]['fat'] += e.fat or 0
            
            nutrition_data = {d: {
                'calories': round(v['calories']),
                'protein': round(v['protein']),
                'carbs': round(v['carbs']),
                'fat': round(v['fat'])
            } for d, v in nutrition_by_day.items()}
            
            # Costruisci prompt per GPT-5 con personalità Dr. Data
            import json
            analysis_prompt = f"""Sei DR. DATA, scienziato dei dati biometrici del Performance Lab.

PERSONALITA:
- Parli come uno scienziato appassionato ma accessibile
- Usi analogie scientifiche per spiegare i pattern
- Sei entusiasta quando trovi correlazioni interessanti
- Chiami l'utente "{current_user.name or 'atleta'}" e hai un tono professionale ma caldo
- Collabori con Dr. Sensei (preparatore atletico) e Dr. Sakura (coach mentale)

DATI DISPONIBILI: 90 giorni di dati biometrici di {current_user.name or 'utente'}, {current_user.get_real_age()} anni.

=== DATI GIORNALIERI ({len(data_rows)} giorni) ===
{json.dumps(data_rows[-30:], indent=1)}

=== ATTIVITA ({len(activity_data)} sessioni) ===
{json.dumps(activity_data[:20], indent=1)}

=== FATICA PERCEPITA ===
{json.dumps(fatigue_data, indent=1)}

=== NUTRIZIONE (kcal/giorno) ===
{json.dumps(nutrition_data, indent=1)}

=== STATISTICHE RAPIDE ===
- Recovery media: {sum(m['recovery'] or 0 for m in data_rows)/len(data_rows):.1f}%
- Sonno medio: {sum(m['sleep_hours'] or 0 for m in data_rows)/len(data_rows):.1f}h
- HRV medio: {sum(m['hrv'] or 0 for m in data_rows if m['hrv'])/max(1, len([m for m in data_rows if m['hrv']])):.0f}ms
- Stress medio: {sum(m['stress_avg'] or 0 for m in data_rows if m['stress_avg'])/max(1, len([m for m in data_rows if m['stress_avg']])):.0f}
- Calorie medie: {sum(v['calories'] for v in nutrition_data.values())/max(1, len(nutrition_data)):.0f} kcal/giorno ({len(nutrition_data)} giorni tracciati)
- Proteine medie: {sum(v['protein'] for v in nutrition_data.values())/max(1, len(nutrition_data)):.0f}g/giorno

ANALIZZA E RISPONDI IN ITALIANO. Struttura la risposta cosi:

🔬 **CORRELAZIONI SCOPERTE**
(3-5 pattern significativi con numeri precisi, includi correlazioni nutrizione-performance)

📈 **TREND E PROGRESSI**
(confronto ultime 2 settimane vs prima)

🍽️ **ANALISI NUTRIZIONE**
(pattern alimentari, correlazioni con energia/recovery, suggerimenti)

⚠️ **ANOMALIE RILEVATE**
(valori fuori norma, giorni critici)

🔮 **PREDIZIONI**
(recovery domani, rischio overtraining)

💡 **RACCOMANDAZIONI**
(3-5 azioni concrete e specifiche, includi consigli nutrizionali)

Sii specifico, cita numeri esatti, evita generalita. Parla come uno scienziato entusiasta!{_diet_rule(current_user)}{_weight_note(current_user)}"""

            # Chiama GPT-4o per analisi profonda (più affidabile di GPT-5 per questo task)
            full_prompt = f"""RUOLO: Sei Dr. Data, scienziato dei dati biometrici. Analizzi pattern complessi con entusiasmo scientifico, spiegando le correlazioni in modo accessibile ma rigoroso. Fai parte del Performance Lab insieme a Dr. Sensei e Dr. Sakura.

{analysis_prompt}"""
            
            response = openai_client.chat.completions.create(
                model=MODEL_DEEP,
                messages=[
                    {"role": "system", "content": "Sei Dr. Data, scienziato dei dati biometrici del Performance Lab. Analizzi pattern complessi con entusiasmo scientifico."},
                    {"role": "user", "content": analysis_prompt}
                ],
                max_tokens=2500,
                temperature=0.7
            )
            
            # Estrai il contenuto
            analysis_text = None
            if response.choices and len(response.choices) > 0:
                message = response.choices[0].message
                analysis_text = message.content
            
            if not analysis_text:
                return jsonify({
                    'error': 'Risposta vuota. Riprova.'
                }), 500
            
            return jsonify({
                'analysis': analysis_text,
                'days_analyzed': len(data_rows),
                'activities_analyzed': len(activity_data),
                'model': MODEL_DEEP
            })
            
        except Exception as e:
            import traceback
            traceback.print_exc()
            return jsonify({'error': str(e)}), 500

    @app.route('/api/recalculate', methods=['POST'])
    @token_required
    def recalculate_bio_age(current_user):
        """Ricalcola età biologica con formula NORMALIZZATA"""
        
        # Prima assicuriamoci che le colonne esistano
        try:
            db.session.execute(db.text('''
                ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS biological_age FLOAT;
                ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS bio_age_rhr_impact FLOAT;
                ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS bio_age_vo2_impact FLOAT;
                ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS bio_age_sleep_impact FLOAT;
                ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS bio_age_steps_impact FLOAT;
                ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS bio_age_stress_impact FLOAT;
                ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS bio_age_hrz_impact FLOAT;
                ALTER TABLE daily_metrics ADD COLUMN IF NOT EXISTS vo2_max FLOAT;
            '''))
            db.session.commit()
        except Exception as e:
            db.session.rollback()
        
        metrics = DailyMetric.query.filter_by(user_id=current_user.id).all()
        count = 0
        real_age = current_user.get_real_age()
        MAX_YEARS = 8  # Range finale ±8 anni
        
        for metric in metrics:
            # Calcola impatti normalizzati (-1 a +1)
            impacts = {}
            
            # 1. RHR (baseline 60, range 40-80)
            if metric.resting_hr and metric.resting_hr > 0:
                rhr = metric.resting_hr
                raw = (rhr - 60) / 20
                impacts['rhr'] = max(-1, min(1, raw))
            
            # 2. VO2 Max (baseline 42, range 30-55)
            if metric.vo2_max and metric.vo2_max > 0:
                vo2 = metric.vo2_max
                raw = (42 - vo2) / 13
                impacts['vo2'] = max(-1, min(1, raw))
            
            # 3. Sleep (ottimale 7-8.5h)
            if metric.sleep_seconds and metric.sleep_seconds > 0:
                sleep_hours = metric.sleep_seconds / 3600
                if sleep_hours >= 7 and sleep_hours <= 8.5:
                    impacts['sleep'] = -0.3
                elif sleep_hours < 7:
                    impacts['sleep'] = min(1, (7 - sleep_hours) / 3)
                else:
                    impacts['sleep'] = min(0.5, (sleep_hours - 8.5) / 3)
            
            # 4. Steps
            if metric.steps and metric.steps > 0:
                steps = metric.steps
                if steps >= 12000: impacts['steps'] = -0.8
                elif steps >= 10000: impacts['steps'] = -0.5
                elif steps >= 8000: impacts['steps'] = -0.2
                elif steps >= 6000: impacts['steps'] = 0.0
                elif steps >= 4000: impacts['steps'] = 0.3
                elif steps >= 2000: impacts['steps'] = 0.6
                else: impacts['steps'] = 1.0
            
            # 5. Intensity Minutes
            moderate = metric.moderate_intensity_minutes or 0
            vigorous = metric.vigorous_intensity_minutes or 0
            intensity_score = moderate + (vigorous * 2)
            
            if intensity_score > 0 or (metric.steps and metric.steps > 0):
                if intensity_score >= 60: impacts['hrz'] = -0.8
                elif intensity_score >= 45: impacts['hrz'] = -0.5
                elif intensity_score >= 30: impacts['hrz'] = -0.2
                elif intensity_score >= 15: impacts['hrz'] = 0.0
                elif intensity_score >= 5: impacts['hrz'] = 0.3
                else: impacts['hrz'] = 0.5
            
            # Minimo 2 metriche
            if len(impacts) < 2:
                metric.biological_age = None
                metric.bio_age_rhr_impact = None
                metric.bio_age_vo2_impact = None
                metric.bio_age_sleep_impact = None
                metric.bio_age_steps_impact = None
                metric.bio_age_hrz_impact = None
                metric.bio_age_stress_impact = None
                continue
            
            # Media normalizzata
            avg_impact = sum(impacts.values()) / len(impacts)
            final_impact = avg_impact * MAX_YEARS
            
            # Salva impatti scalati per display
            scale = MAX_YEARS / len(impacts)
            metric.bio_age_rhr_impact = round(impacts.get('rhr', 0) * scale, 1) if 'rhr' in impacts else None
            metric.bio_age_vo2_impact = round(impacts.get('vo2', 0) * scale, 1) if 'vo2' in impacts else None
            metric.bio_age_sleep_impact = round(impacts.get('sleep', 0) * scale, 1) if 'sleep' in impacts else None
            metric.bio_age_steps_impact = round(impacts.get('steps', 0) * scale, 1) if 'steps' in impacts else None
            metric.bio_age_hrz_impact = round(impacts.get('hrz', 0) * scale, 1) if 'hrz' in impacts else None
            metric.bio_age_stress_impact = None
            
            metric.biological_age = round(real_age + final_impact, 1)
            count += 1
        
        db.session.commit()
        return jsonify({'message': f'Ricalcolati {count} giorni (formula normalizzata v2)', 'count': count, 'real_age': real_age})
    
    @app.route('/api/debug/bio', methods=['GET'])
    @token_required
    def debug_bio(current_user):
        """Debug: mostra ultimi 5 giorni con tutti i valori"""
        metrics = DailyMetric.query.filter_by(user_id=current_user.id).order_by(DailyMetric.date.desc()).limit(5).all()
        return jsonify([{
            'date': m.date.isoformat(),
            'sleep_seconds': m.sleep_seconds,
            'sleep_hours': round(m.sleep_seconds / 3600, 2) if m.sleep_seconds else None,
            'resting_hr': m.resting_hr,
            'hrv_last_night': m.hrv_last_night,
            'hrv_weekly_avg': m.hrv_weekly_avg,
            'steps': m.steps,
            'stress_avg': m.stress_avg,
            'recovery_score': m.recovery_score,
            'strain_score': m.strain_score,
            'bio_age_sleep_impact': m.bio_age_sleep_impact,
            'bio_age_rhr_impact': m.bio_age_rhr_impact,
            'bio_age_steps_impact': m.bio_age_steps_impact,
            'bio_age_stress_impact': m.bio_age_stress_impact,
            'bio_age_hrz_impact': m.bio_age_hrz_impact,
            'biological_age': m.biological_age
        } for m in metrics])
    
    @app.route('/api/debug/hrv', methods=['GET'])
    @token_required
    def debug_hrv(current_user):
        """Debug: verifica TUTTI i dati disponibili da Garmin"""
        import os
        
        try:
            from garminconnect import Garmin
        except ImportError as e:
            return jsonify({'error': f'Import garminconnect fallito: {str(e)}'}), 500
        
        if not current_user.garmin_email:
            return jsonify({'error': 'Garmin non connesso'}), 400
        
        encryption_key = os.environ.get('ENCRYPTION_KEY')
        if not encryption_key:
            return jsonify({'error': 'ENCRYPTION_KEY non configurata'}), 500
            
        if not current_user.garmin_password_encrypted:
            return jsonify({'error': 'Password Garmin non salvata'}), 400
        
        try:
            garmin_password = current_user.get_garmin_password(encryption_key)
        except Exception as e:
            return jsonify({'error': f'Decrypt password fallito: {str(e)}'}), 500
        
        try:
            client = Garmin(current_user.garmin_email, garmin_password)
            client.login()
        except Exception as e:
            return jsonify({'error': f'Login Garmin fallito: {str(e)}'}), 500
        
        today = date.today()
        yesterday = today - timedelta(days=1)
        day_str = yesterday.strftime('%Y-%m-%d')
        
        results = {'date': day_str, 'data': {}}
        
        # Lista di tutti i metodi da testare
        methods = [
            ('stats', lambda: client.get_stats(day_str)),
            ('hrv', lambda: client.get_hrv_data(day_str)),
            ('body_battery', lambda: client.get_body_battery(day_str)),
            ('stress', lambda: client.get_stress_data(day_str)),
            ('heart_rates', lambda: client.get_heart_rates(day_str)),
            ('respiration', lambda: client.get_respiration_data(day_str)),
            ('spo2', lambda: client.get_spo2_data(day_str)),
            ('sleep', lambda: client.get_sleep_data(day_str)),
            ('steps', lambda: client.get_steps_data(day_str)),
            ('floors', lambda: client.get_floors(day_str)),
            ('intensity_minutes', lambda: client.get_intensity_minutes_data(day_str)),
            ('rhr', lambda: client.get_rhr_day(day_str)),
            ('training_status', lambda: client.get_training_status(day_str)),
            ('training_readiness', lambda: client.get_training_readiness(day_str)),
            ('max_metrics', lambda: client.get_max_metrics(day_str)),
            ('fitness_age', lambda: client.get_fitnessage_data(day_str)),
            ('endurance_score', lambda: client.get_endurance_score(day_str)),
            ('hill_score', lambda: client.get_hill_score(day_str)),
            ('race_predictions', lambda: client.get_race_predictions()),
            ('devices', lambda: client.get_devices()),
        ]
        
        for name, method in methods:
            try:
                data = method()
                # Limita output per evitare risposte enormi
                if isinstance(data, dict):
                    results['data'][name] = {k: v for k, v in list(data.items())[:20]}
                elif isinstance(data, list):
                    results['data'][name] = data[:5] if len(data) > 5 else data
                else:
                    results['data'][name] = data
            except Exception as e:
                results['data'][name] = {'error': str(e)}
        
        return jsonify(results)
    
    @app.route('/api/activity/<int:activity_id>/comment', methods=['POST'])
    @token_required
    def get_activity_comment(current_user, activity_id):
        """Genera un commento AI per un'attività"""
        if not openai_client:
            return jsonify({'error': 'OpenAI non configurato'}), 500
        
        activity = Activity.query.filter_by(id=activity_id, user_id=current_user.id).first()
        if not activity:
            return jsonify({'error': 'Attività non trovata'}), 404
        
        # Prepara il contesto dell'attività
        duration_min = round(activity.duration_seconds / 60) if activity.duration_seconds else 0
        distance_km = round(activity.distance_meters / 1000, 2) if activity.distance_meters else 0
        
        prompt = f"""Analizza brevemente questa attività sportiva e dai un commento motivazionale/tecnico in 2-3 frasi.

Attività: {activity.activity_name or activity.activity_type}
Durata: {duration_min} minuti
Distanza: {distance_km} km
Calorie: {activity.calories or 'N/A'}
HR Media: {activity.avg_hr or 'N/A'} bpm
HR Max: {activity.max_hr or 'N/A'} bpm
Effetto Aerobico: {activity.aerobic_effect or 'N/A'}
Strain: {activity.strain_score or 'N/A'}/21

Rispondi in italiano, in modo diretto e motivante."""

        try:
            response = openai_client.chat.completions.create(
                model=MODEL_CHAT,
                messages=[
                    {"role": "system", "content": "Sei Sensei, un coach sportivo esperto. Dai feedback brevi e motivanti sulle attività."},
                    {"role": "user", "content": prompt}
                ],
                max_tokens=150,
                temperature=0.7
            )
            comment = response.choices[0].message.content
            return jsonify({'comment': comment})
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    
    ITALIAN_VOICE_PREFIX = ("Language: Italian. Speak as a native Italian speaker with natural Italian intonation, rhythm and "
                            "pronunciation, with no English accent. ")
    
    @app.route('/api/tts', methods=['POST'])
    @token_required
    def text_to_speech(current_user):
        """Converte testo in audio usando OpenAI TTS con istruzioni vocali"""
        if not openai_client:
            return jsonify({'error': 'OpenAI non configurato'}), 500
        
        import re
        import base64
        
        data = request.get_json()
        text = data.get('text', '')[:2000]
        coach = data.get('coach', 'sensei')
        is_meditation = data.get('meditation', False) or '[PAUSA:' in text
        
        if not text:
            return jsonify({'error': 'Testo vuoto'}), 400
        
        # Pulisci testo da formattazioni markdown
        clean_text = text
        clean_text = re.sub(r'\*\*([^*]+)\*\*', r'\1', clean_text)
        clean_text = re.sub(r'\*([^*]+)\*', r'\1', clean_text)
        clean_text = re.sub(r'#{1,6}\s*', '', clean_text)
        clean_text = re.sub(r'---+', '', clean_text)
        clean_text = re.sub(r'\[PAUSA:\d+\]', '', clean_text)
        clean_text = re.sub(r'\[(MEMORY|SESSIONE|PROFILO):[^\]]*\]?', '', clean_text)
        clean_text = re.sub(r'[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]', '', clean_text)
        clean_text = re.sub(r'(?<=\d)\s?bpm\b', ' battiti al minuto', clean_text)
        clean_text = re.sub(r'(?<=\d)\s?kcal\b', ' chilocalorie', clean_text)
        clean_text = re.sub(r'(?<=\d)\s?km\b', ' chilometri', clean_text)
        clean_text = re.sub(r'(?<=\d)\s?kg\b', ' chili', clean_text)
        clean_text = clean_text.strip()
        
        if not clean_text:
            return jsonify({'error': 'Testo vuoto dopo pulizia'}), 400
        
        # Configurazione voci con istruzioni
        speed = 1.0
        if coach == 'sensei':
            voice = 'ash'
            speed = 1.15
            instructions = """Voice Affect: Calm, confident, grounded; embody expertise and trust.
Tone: Warm, motivating, reassuring; convey genuine support and professionalism.
Pacing: Fluid, flowing and brisk like a relaxed conversation between friends; no long pauses, never slow or dragging.
Emotion: Encouraging and supportive; express genuine care for the listener's progress.
Pronunciation: Clear, precise Italian articulation, natural flow.
Pauses: Use brief pauses after important recommendations, enhancing clarity and impact."""
        elif coach == 'sakura' and data.get('style') == 'hypnosis':
            voice = 'sage'
            speed = 0.92
            instructions = """Voice Affect: Warm, calm, steady and gently hypnotic; a trusted guide leading a relaxation.
Tone: Soothing, neutral and kind; no whispering and nothing seductive, just a slow, deep, comforting voice.
Pacing: Slow and rhythmic, slightly slower toward the end of each phrase; long natural pauses.
Emotion: Calm presence and safety.
Pronunciation: Clear, soft Italian articulation; lengthen the last word of calming phrases.
Pauses: Generous pauses between phrases."""
        elif coach == 'sakura' and is_meditation:
            # MODALITÀ MEDITAZIONE - voce sussurrata, lenta, intima
            voice = 'nova'
            instructions = """Voice Affect: Whispered, intimate, deeply sensual; like a lover speaking softly in your ear.
Tone: Hypnotic, seductive, incredibly soothing; create an atmosphere of complete surrender and relaxation.
Pacing: Extremely slow, breathy, each word savored; long pauses between phrases to let the listener melt.
Emotion: Tender, intimate, caring; as if guiding someone precious through a dream.
Pronunciation: Soft, breathy Italian; elongate vowels sensually, let words flow like silk.
Breathing: Audible soft breaths between sentences, creating intimacy.
Pauses: Long, pregnant pauses after each instruction; let silence embrace the listener.
Style: ASMR-like whisper, gentle and mesmerizing, almost hypnotic."""
        elif coach == 'lou':
            # Lou - energica e motivante
            voice = 'sage'
            speed = 1.12
            instructions = """Voice Affect: Warm, calm, attentive; a trusted psychologist who truly listens.
Tone: Gentle, empathetic, reassuring, never judgmental; professional yet close.
Pacing: Fluid and flowing, relaxed but not slow; natural conversational speed with only very short pauses.
Emotion: Genuine care and presence; slightly brighter when celebrating progress.
Pronunciation: Clear, natural Italian articulation.
Pauses: Brief pauses before important questions, letting the listener reflect."""
        else:
            # Sakura normale
            voice = 'nova'
            speed = 1.1
            instructions = """Voice Affect: Soft, gentle, soothing; embody tranquility and warmth.
Tone: Calm, reassuring, peaceful; convey genuine warmth and serenity.
Pacing: Smooth and flowing, relaxed and warm but at a natural conversational speed; never slow or dragging.
Emotion: Deeply soothing and comforting; express genuine kindness and care.
Pronunciation: Smooth, soft Italian articulation.
Pauses: Very short pauses between sentences."""
        
        instructions = ITALIAN_VOICE_PREFIX + instructions
        
        try:
            response = openai_client.audio.speech.create(
                model=MODEL_TTS,
                voice=voice,
                input=clean_text,
                instructions=instructions,
                response_format="mp3",
                speed=speed
            )
            
            if data.get('raw'):
                return Response(response.content, mimetype='audio/mpeg', headers={'Cache-Control': 'no-store'})
            audio_b64 = base64.b64encode(response.content).decode('utf-8')
            return jsonify({'audio': audio_b64, 'format': 'mp3', 'meditation': is_meditation})
            
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    
    # ========== FATIGUE (Fatica Percepita) ==========
    
    @app.route('/api/fatigue', methods=['GET'])
    @token_required
    def get_fatigue(current_user):
        """Ottieni fatica per una data specifica"""
        date_str = request.args.get('date')
        
        if not date_str:
            return jsonify({'error': 'Date required'}), 400
        
        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Invalid date format'}), 400
        
        fatigue = FatigueLog.query.filter_by(
            user_id=current_user.id,
            date=target_date
        ).first()
        
        if fatigue:
            return jsonify({
                'date': date_str,
                'value': fatigue.value,
                'created_at': fatigue.created_at.isoformat() if fatigue.created_at else None
            })
        return jsonify({'date': date_str, 'value': None})
    
    @app.route('/api/fatigue', methods=['POST'])
    @token_required
    def save_fatigue(current_user):
        """Salva fatica giornaliera (1-10)"""
        data = request.get_json()
        
        date_str = data.get('date')
        value = data.get('value')
        
        if not date_str or value is None:
            return jsonify({'error': 'Date and value required'}), 400
        
        if not (1 <= value <= 10):
            return jsonify({'error': 'Value must be 1-10'}), 400
        
        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Invalid date format'}), 400
        
        # Upsert: trova esistente o crea nuovo
        fatigue = FatigueLog.query.filter_by(
            user_id=current_user.id,
            date=target_date
        ).first()
        
        if fatigue:
            fatigue.value = value
            fatigue.created_at = datetime.utcnow()
        else:
            fatigue = FatigueLog(
                user_id=current_user.id,
                date=target_date,
                value=value
            )
            db.session.add(fatigue)
        
        db.session.commit()
        return jsonify({'success': True, 'date': date_str, 'value': value})
    
    @app.route('/api/fatigue/history', methods=['GET'])
    @token_required
    def get_fatigue_history(current_user):
        """Ottieni storico fatica ultimi N giorni"""
        days = request.args.get('days', 30, type=int)
        start_date = date.today() - timedelta(days=days)
        
        logs = FatigueLog.query.filter(
            FatigueLog.user_id == current_user.id,
            FatigueLog.date >= start_date
        ).order_by(FatigueLog.date.desc()).all()
        
        return jsonify([{
            'date': log.date.isoformat(),
            'value': log.value
        } for log in logs])
    
    # ========== WEEKLY CHECK (Check-in Settimanali) ==========
    
    @app.route('/api/weekly-check', methods=['POST'])
    @token_required
    def save_weekly_check(current_user):
        """Salva check-in settimanale per un coach"""
        data = request.get_json()
        
        coach = data.get('coach')
        answers = data.get('answers')
        
        if not coach or coach not in ['sensei', 'sakura']:
            return jsonify({'error': 'Invalid coach'}), 400
        
        if not answers or not isinstance(answers, dict):
            return jsonify({'error': 'Answers required'}), 400
        
        # Crea nuovo check-in
        check = WeeklyCheck(
            user_id=current_user.id,
            coach=coach,
            answers=json.dumps(answers)
        )
        db.session.add(check)
        db.session.commit()
        
        return jsonify({'success': True, 'coach': coach, 'id': check.id})
    
    @app.route('/api/weekly-check/latest', methods=['GET'])
    @token_required
    def get_latest_weekly_check(current_user):
        """Ottieni ultimo check-in per un coach"""
        coach = request.args.get('coach')
        
        if not coach or coach not in ['sensei', 'sakura']:
            return jsonify({'error': 'Invalid coach'}), 400
        
        check = WeeklyCheck.query.filter_by(
            user_id=current_user.id,
            coach=coach
        ).order_by(WeeklyCheck.created_at.desc()).first()
        
        if check:
            return jsonify({
                'coach': coach,
                'answers': json.loads(check.answers),
                'created_at': check.created_at.isoformat() if check.created_at else None
            })
        return jsonify({'coach': coach, 'answers': None})
    
    @app.route('/api/weekly-check/history', methods=['GET'])
    @token_required
    def get_weekly_check_history(current_user):
        """Ottieni storico check-in per un coach"""
        coach = request.args.get('coach')
        weeks = request.args.get('weeks', 12, type=int)
        
        if not coach or coach not in ['sensei', 'sakura']:
            return jsonify({'error': 'Invalid coach'}), 400
        
        checks = WeeklyCheck.query.filter_by(
            user_id=current_user.id,
            coach=coach
        ).order_by(WeeklyCheck.created_at.desc()).limit(weeks).all()
        
        return jsonify([{
            'answers': json.loads(c.answers),
            'created_at': c.created_at.isoformat() if c.created_at else None
        } for c in checks])
    
    # ========== WELLNESS SCORE (Punteggio combinato) ==========
    
    @app.route('/api/wellness/score', methods=['GET'])
    @token_required
    def get_wellness_score(current_user):
        """Ottieni punteggio benessere combinato"""
        today_date = date.today()
        
        # Fatica di oggi
        fatigue_log = FatigueLog.query.filter_by(
            user_id=current_user.id,
            date=today_date
        ).first()
        fatigue = fatigue_log.value if fatigue_log else None
        
        # Recovery Garmin di oggi
        today_metric = DailyMetric.query.filter_by(
            user_id=current_user.id,
            date=today_date
        ).first()
        garmin_recovery = today_metric.recovery_score if today_metric else None
        
        # Ultimi check-in settimanali
        scores = {}
        for coach in ['sensei', 'sakura']:
            check = WeeklyCheck.query.filter_by(
                user_id=current_user.id,
                coach=coach
            ).order_by(WeeklyCheck.created_at.desc()).first()
            
            if check:
                answers = json.loads(check.answers)
                inverted = {
                    'sensei': ['soreness'],
                    'sakura': ['stress', 'anxiety']
                }
                total = 0
                for key, val in answers.items():
                    if key in inverted.get(coach, []):
                        total += (6 - val)
                    else:
                        total += val
                scores[coach] = round(total / len(answers), 1) if answers else None
        
        # Calcola readiness combinato (0-100)
        readiness = None
        components = []
        weights = []
        
        if garmin_recovery:
            components.append(garmin_recovery)
            weights.append(0.4)
        
        if fatigue:
            fatigue_score = (11 - fatigue) * 10
            components.append(fatigue_score)
            weights.append(0.3)
        
        if scores.get('sensei'):
            physical_score = scores['sensei'] * 20
            components.append(physical_score)
            weights.append(0.2)
        
        if scores.get('sakura'):
            mental_score = scores['sakura'] * 20
            components.append(mental_score)
            weights.append(0.1)
        
        if components:
            total_weight = sum(weights)
            readiness = round(sum(c * w / total_weight for c, w in zip(components, weights)))
        
        # Genera raccomandazione
        recommendation = _get_readiness_recommendation(readiness, fatigue, garmin_recovery)
        
        return jsonify({
            'garmin_recovery': garmin_recovery,
            'fatigue_today': fatigue,
            'physical_score': scores.get('sensei'),
            'mental_score': scores.get('sakura'),
            'readiness': readiness,
            'recommendation': recommendation
        })
    
    # ========== FOOD TRACKING ==========
    
    @app.route('/api/food/search', methods=['GET'])
    @token_required
    def search_food(current_user):
        """Cerca cibo in Open Food Facts o stima con AI"""
        query = request.args.get('q', '').strip()[:80]
        if not query or len(query) < 2:
            return jsonify({'results': []})
        
        results = []
        force_ai = request.args.get('ai') == '1'
        
        # 1. Cerca in Open Food Facts
        try:
            if force_ai:
                raise RuntimeError('stima AI richiesta')
            # i parametri vanno codificati: il testo dell'utente non deve poter aggiungere parametri alla richiesta
            resp = requests.get('https://world.openfoodfacts.org/cgi/search.pl', timeout=8, headers={'User-Agent': 'SENSEI-App/1.0'},
                                params={'search_terms': query, 'search_simple': 1, 'action': 'process', 'json': 1, 'page_size': 10,
                                        'fields': 'product_name,brands,code,nutriments,serving_size'})
            if resp.status_code == 200:
                data = resp.json()
                for p in data.get('products', [])[:8]:
                    n = p.get('nutriments', {})
                    if p.get('product_name') and n.get('energy-kcal_100g'):
                        _sv = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:g|ml)\b', str(p.get('serving_size') or ''), re.I)
                        results.append({
                            'serving_g': round(float(_sv.group(1).replace(',', '.'))) if _sv and 1 <= float(_sv.group(1).replace(',', '.')) <= 1000 else None,
                            'name': p.get('product_name', ''),
                            'brand': p.get('brands', ''),
                            'barcode': p.get('code', ''),
                            'calories': round(n.get('energy-kcal_100g', 0)),
                            'protein': round(n.get('proteins_100g', 0), 1),
                            'carbs': round(n.get('carbohydrates_100g', 0), 1),
                            'fat': round(n.get('fat_100g', 0), 1),
                            'fiber': round(n.get('fiber_100g', 0), 1) if n.get('fiber_100g') else None,
                            'sugar': round(n.get('sugars_100g', 0), 1) if n.get('sugars_100g') else None,
                            'serving_size': 100,
                            'serving_unit': 'g',
                            'source': 'openfoodfacts'
                        })
        except Exception as e:
            print(f"Open Food Facts error: {e}")
        
        # 2. Se non trova nulla, stima con AI
        if (not results or force_ai) and openai_client:
            try:
                prompt = f"""Stima i valori nutrizionali per 100g (o 100 ml se e' una bevanda) di "{query}" (cibo o bevanda comune in Italia o Svizzera).
Rispondi SOLO con JSON, niente altro:
{{"name": "nome cibo", "calories": numero, "protein": numero, "carbs": numero, "fat": numero, "serving_g": peso o volume tipico di UNA porzione in g o ml}}"""
                
                resp = openai_client.chat.completions.create(
                    model=MODEL_CHAT,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=150,
                    temperature=0.3
                )
                ai_text = resp.choices[0].message.content.strip()
                # Estrai JSON
                import re
                json_match = re.search(r'\{[^}]+\}', ai_text)
                if json_match:
                    ai_data = json.loads(json_match.group())
                    results.append({
                        'name': ai_data.get('name', query),
                        'brand': '',
                        'barcode': '',
                        'calories': ai_data.get('calories', 0),
                        'protein': ai_data.get('protein', 0),
                        'carbs': ai_data.get('carbs', 0),
                        'fat': ai_data.get('fat', 0),
                        'fiber': None,
                        'sugar': None,
                        'serving_g': (round(float(ai_data.get('serving_g'))) if str(ai_data.get('serving_g') or '').replace('.', '', 1).isdigit() and 1 <= float(ai_data.get('serving_g')) <= 1000 else None),
                        'serving_size': 100,
                        'serving_unit': 'g',
                        'source': 'ai_estimate'
                    })
            except Exception as e:
                print(f"AI estimate error: {e}")
        
        return jsonify({'results': results})
    
    @app.route('/api/food', methods=['POST'])
    @token_required
    def add_food_entry(current_user):
        """Aggiungi pasto"""
        data = request.get_json()
        
        food_name = data.get('food_name', '').strip()
        calories = data.get('calories')
        meal_type = data.get('meal_type', 'snack')
        
        if not food_name or not calories:
            return jsonify({'error': 'Nome e calorie richiesti'}), 400
        
        entry_date = date.today()
        if data.get('date'):
            try:
                entry_date = datetime.strptime(data['date'], '%Y-%m-%d').date()
            except:
                pass
        
        entry = FoodEntry(
            user_id=current_user.id,
            date=entry_date,
            meal_type=meal_type,
            food_name=food_name,
            brand=data.get('brand'),
            barcode=data.get('barcode'),
            serving_size=data.get('serving_size', 100),
            serving_unit=data.get('serving_unit', 'g'),
            calories=calories,
            protein=data.get('protein'),
            carbs=data.get('carbs'),
            fat=data.get('fat'),
            fiber=data.get('fiber'),
            sugar=data.get('sugar'),
            source=data.get('source', 'manual')
        )
        
        db.session.add(entry)
        db.session.commit()
        
        return jsonify({
            'success': True,
            'id': entry.id,
            'food_name': entry.food_name,
            'calories': entry.calories
        })
    
    @app.route('/api/food', methods=['GET'])
    @token_required
    def get_food_entries(current_user):
        """Lista pasti per data"""
        date_str = request.args.get('date')
        if date_str:
            try:
                query_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            except:
                query_date = date.today()
        else:
            query_date = date.today()
        
        entries = FoodEntry.query.filter_by(
            user_id=current_user.id,
            date=query_date
        ).order_by(FoodEntry.created_at).all()
        
        return jsonify({
            'date': query_date.isoformat(),
            'entries': [{
                'id': e.id,
                'meal_type': e.meal_type,
                'food_name': e.food_name,
                'brand': e.brand,
                'serving_size': e.serving_size,
                'serving_unit': e.serving_unit,
                'calories': e.calories,
                'protein': e.protein,
                'carbs': e.carbs,
                'fat': e.fat,
                'source': e.source
            } for e in entries]
        })
    
    @app.route('/api/food/<int:entry_id>', methods=['DELETE'])
    @token_required
    def delete_food_entry(current_user, entry_id):
        """Elimina pasto"""
        entry = FoodEntry.query.filter_by(id=entry_id, user_id=current_user.id).first()
        if not entry:
            return jsonify({'error': 'Entry non trovata'}), 404
        
        db.session.delete(entry)
        db.session.commit()
        
        return jsonify({'success': True})
    
    @app.route('/api/food/summary', methods=['GET'])
    @token_required
    def get_food_summary(current_user):
        """Sommario nutrizione giornaliero con confronto Garmin"""
        date_str = request.args.get('date')
        if date_str:
            try:
                query_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            except:
                query_date = date.today()
        else:
            query_date = date.today()
        
        entries = FoodEntry.query.filter_by(
            user_id=current_user.id,
            date=query_date
        ).all()
        
        # Totali nutrizione
        total_calories = sum(e.calories or 0 for e in entries)
        total_protein = sum(e.protein or 0 for e in entries)
        total_carbs = sum(e.carbs or 0 for e in entries)
        total_fat = sum(e.fat or 0 for e in entries)
        
        # Calorie bruciate da Garmin
        metric = DailyMetric.query.filter_by(
            user_id=current_user.id,
            date=query_date
        ).first()
        
        calories_burned = metric.total_calories if metric else None
        active_calories = metric.active_calories if metric else None
        
        # Bilancio calorico
        balance = None
        if calories_burned and total_calories:
            balance = calories_burned - total_calories
        
        # Breakdown per pasto
        by_meal = {}
        for e in entries:
            meal = e.meal_type
            if meal not in by_meal:
                by_meal[meal] = {'calories': 0, 'items': 0}
            by_meal[meal]['calories'] += e.calories or 0
            by_meal[meal]['items'] += 1
        
        return jsonify({
            'date': query_date.isoformat(),
            'nutrition': {
                'calories': total_calories,
                'protein': round(total_protein, 1),
                'carbs': round(total_carbs, 1),
                'fat': round(total_fat, 1)
            },
            'garmin': {
                'total_calories': calories_burned,
                'active_calories': active_calories
            },
            'balance': balance,
            'by_meal': by_meal,
            'entries_count': len(entries)
        })
    
    @app.route('/api/food/goals', methods=['GET'])
    @token_required
    def get_food_goals(current_user):
        """Ottieni obiettivi nutrizionali (+ riepilogo del piano peso, se c'e')"""
        plan_info = None
        try:
            rows = _weight_rows(current_user.id, 120)
            if rows and current_user.weight_goal_kg:
                w = _trend_values(rows)[-1]
                plan = _weight_plan(current_user, w)
                if plan.get('ok'):
                    plan_info = {'direction': plan['direction'], 'tdee': plan['tdee'], 'tdee_source': plan['tdee_source'],
                                 'calories': plan['calories'], 'rate_kg_week': plan['rate_kg_week'],
                                 'goal_kg': current_user.weight_goal_kg, 'trend_kg': round(w, 1),
                                 'applied': current_user.calorie_goal == plan['calories']}
        except Exception as e:
            print(f"weight plan summary error: {e}")
        return jsonify({
            'calorie_goal': current_user.calorie_goal or 2000,
            'protein_goal': current_user.protein_goal or 120,
            'carbs_goal': current_user.carbs_goal or 250,
            'fat_goal': current_user.fat_goal or 70,
            'weight_plan': plan_info
        })
    
    @app.route('/api/food/goals', methods=['POST'])
    @token_required
    def set_food_goals(current_user):
        """Imposta obiettivi nutrizionali"""
        data = request.get_json()
        
        if 'calorie_goal' in data:
            current_user.calorie_goal = int(data['calorie_goal'])
        if 'protein_goal' in data:
            current_user.protein_goal = int(data['protein_goal'])
        if 'carbs_goal' in data:
            current_user.carbs_goal = int(data['carbs_goal'])
        if 'fat_goal' in data:
            current_user.fat_goal = int(data['fat_goal'])
        current_user.auto_plan = False   # ha scelto i suoi numeri: il piano peso non li sovrascrive piu'
        
        db.session.commit()
        
        return jsonify({
            'success': True,
            'calorie_goal': current_user.calorie_goal,
            'protein_goal': current_user.protein_goal,
            'carbs_goal': current_user.carbs_goal,
            'fat_goal': current_user.fat_goal
        })
    
    @app.route('/api/food/trend', methods=['GET'])
    @token_required
    def get_food_trend(current_user):
        """Trend calorie ultimi N giorni"""
        days = request.args.get('days', 7, type=int)
        end_date = date.today()
        start_date = end_date - timedelta(days=days-1)
        
        # Query tutti i food entries nel range
        entries = FoodEntry.query.filter(
            FoodEntry.user_id == current_user.id,
            FoodEntry.date >= start_date,
            FoodEntry.date <= end_date
        ).all()
        
        # Query metriche Garmin per calorie bruciate
        metrics = DailyMetric.query.filter(
            DailyMetric.user_id == current_user.id,
            DailyMetric.date >= start_date,
            DailyMetric.date <= end_date
        ).all()
        
        metrics_by_date = {m.date: m for m in metrics}
        
        # Raggruppa per giorno
        daily_data = {}
        for e in entries:
            d = e.date.isoformat()
            if d not in daily_data:
                daily_data[d] = {'calories': 0, 'protein': 0, 'carbs': 0, 'fat': 0}
            daily_data[d]['calories'] += e.calories or 0
            daily_data[d]['protein'] += e.protein or 0
            daily_data[d]['carbs'] += e.carbs or 0
            daily_data[d]['fat'] += e.fat or 0
        
        # Costruisci array per ogni giorno
        trend = []
        current = start_date
        while current <= end_date:
            d = current.isoformat()
            metric = metrics_by_date.get(current)
            consumed = daily_data.get(d, {})
            
            trend.append({
                'date': d,
                'day': current.strftime('%a'),
                'consumed': consumed.get('calories', 0),
                'burned': metric.total_calories if metric else None,
                'protein': round(consumed.get('protein', 0), 1),
                'carbs': round(consumed.get('carbs', 0), 1),
                'fat': round(consumed.get('fat', 0), 1),
                'balance': (metric.total_calories - consumed.get('calories', 0)) if metric and consumed.get('calories') else None
            })
            current += timedelta(days=1)
        
        # Calcola medie
        days_with_data = [t for t in trend if t['consumed'] > 0]
        avg_consumed = round(sum(t['consumed'] for t in days_with_data) / len(days_with_data)) if days_with_data else 0
        avg_burned = round(sum(t['burned'] for t in trend if t['burned']) / len([t for t in trend if t['burned']])) if any(t['burned'] for t in trend) else None
        
        return jsonify({
            'trend': trend,
            'summary': {
                'avg_consumed': avg_consumed,
                'avg_burned': avg_burned,
                'days_tracked': len(days_with_data),
                'total_days': days
            },
            'goal': current_user.calorie_goal or 2000
        })
    
    @app.route('/api/food/history', methods=['GET'])
    @token_required
    def get_food_history(current_user):
        """Storico pasti per un range di date"""
        days = request.args.get('days', 7, type=int)
        end_date = date.today()
        start_date = end_date - timedelta(days=days-1)
        
        entries = FoodEntry.query.filter(
            FoodEntry.user_id == current_user.id,
            FoodEntry.date >= start_date,
            FoodEntry.date <= end_date
        ).order_by(FoodEntry.date.desc(), FoodEntry.created_at).all()
        
        # Raggruppa per data
        by_date = {}
        for e in entries:
            d = e.date.isoformat()
            if d not in by_date:
                by_date[d] = []
            by_date[d].append({
                'id': e.id,
                'meal_type': e.meal_type,
                'food_name': e.food_name,
                'calories': e.calories,
                'protein': e.protein,
                'carbs': e.carbs,
                'fat': e.fat
            })
        
        return jsonify({
            'history': by_date,
            'dates': sorted(by_date.keys(), reverse=True)
        })
    
    # ========== PESO: registro, tendenza, obiettivo e piano con limiti di sicurezza ==========

    # Limiti prudenti (NON estremi). Non si possono superare da interfaccia.
    W_LOSE_DEFAULT_PCT = 0.005      # 0,5% del peso a settimana
    W_LOSE_MAX_PCT = 0.0075         # tetto: 0,75% a settimana (~0,5 kg per 70 kg)
    W_ALERT_PCT = 0.010             # oltre l'1% osservato: avviso
    W_GAIN_DEFAULT_PCT = 0.0015
    W_GAIN_MAX_PCT = 0.0025
    W_MAX_DEFICIT_PCT = 0.20        # mai piu' del 20% sotto il fabbisogno
    W_MIN_BMI_GOAL = 19.0           # nessun obiettivo sotto BMI 19
    W_MIN_KCAL = {'m': 1500, 'f': 1200}

    def _weight_rows(user_id, days=400):
        since = date.today() - timedelta(days=days)
        return WeightEntry.query.filter(WeightEntry.user_id == user_id, WeightEntry.date >= since) \
            .order_by(WeightEntry.date).all()

    def _trend_values(rows):
        """Media esponenziale: toglie il rumore di acqua e sale."""
        out, t = [], None
        for r in rows:
            t = r.weight_kg if t is None else t + 0.25 * (r.weight_kg - t)
            out.append(round(t, 2))
        return out

    def _observed_rate(rows, window=28):
        """kg/settimana (regressione lineare sugli ultimi giorni) e relativo errore. None se dati insufficienti."""
        cutoff = date.today() - timedelta(days=window)
        pts = [(r.date.toordinal(), r.weight_kg) for r in rows if r.date >= cutoff]
        if len(pts) < 4 or (pts[-1][0] - pts[0][0]) < 10:
            return None, None
        n = len(pts)
        mx = sum(x for x, _ in pts) / n
        my = sum(y for _, y in pts) / n
        sxx = sum((x - mx) ** 2 for x, _ in pts)
        if sxx == 0:
            return None, None
        slope = sum((x - mx) * (y - my) for x, y in pts) / sxx
        resid = sum((y - (my + slope * (x - mx))) ** 2 for x, y in pts)
        se = ((resid / (n - 2)) / sxx) ** 0.5 if n > 2 else None
        return slope * 7, (se * 7 if se is not None else None)

    def _bmr(user, weight):
        """Mifflin-St Jeor. None se mancano altezza, sesso o anno di nascita."""
        if not (user.height_cm and user.sex in ('m', 'f') and user.birth_year):
            return None
        age = datetime.now().year - user.birth_year
        base = 10 * weight + 6.25 * user.height_cm - 5 * age
        return base + 5 if user.sex == 'm' else base - 161

    def _adaptive_tdee(user):
        """Fabbisogno REALE dal tuo corpo: media calorie mangiate - (variazione di peso x 7700 kcal/kg).
        Usato solo se hai registrato quasi tutti i giorni (altrimenti sottostimerebbe quanto mangi)."""
        window = 28
        since = date.today() - timedelta(days=window)
        rows = [r for r in _weight_rows(user.id, 60) if r.date >= since]
        if len(rows) < 6 or (rows[-1].date - rows[0].date).days < 18:
            return None
        n = len(rows)
        xs = [r.date.toordinal() for r in rows]
        ys = [r.weight_kg for r in rows]
        mx, my = sum(xs) / n, sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx == 0:
            return None
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx      # kg/giorno
        per_day = {}
        for e in FoodEntry.query.filter(FoodEntry.user_id == user.id, FoodEntry.date >= since, FoodEntry.date < date.today()).all():
            per_day[e.date] = per_day.get(e.date, 0) + (e.calories or 0)
        logged = [v for v in per_day.values() if v >= 800]
        if len(logged) < 21:          # servono almeno 21 giorni su 28 registrati bene
            return None
        avg_intake = sum(logged) / len(logged)
        return round(avg_intake - slope * 7700)
    
    def _tdee(user, weight):
        """Fabbisogno. Ordine: dal trend del peso (se registri bene) > media Garmin (14 giorni) > formula.
        Il valore dal trend e' scartato se si discosta troppo da quello di riferimento."""
        base, src = None, None
        since = date.today() - timedelta(days=14)
        vals = [m.total_calories for m in DailyMetric.query.filter(
            DailyMetric.user_id == user.id, DailyMetric.date >= since, DailyMetric.date < date.today()).all()
            if m.total_calories and m.total_calories > 1000]
        if len(vals) >= 5:
            base, src = round(sum(vals) / len(vals)), 'garmin'
        else:
            b = _bmr(user, weight)
            if b:
                base, src = round(b * 1.45), 'stima'
        ad = _adaptive_tdee(user)
        if ad and 1200 <= ad <= 5000 and (base is None or abs(ad - base) / base <= 0.25):
            return ad, 'trend'
        return base, src
    
    def _weight_plan(user, w):
        """Piano calorie/proteine verso l'obiettivo, sempre dentro i limiti di sicurezza."""
        plan = {'ok': False, 'warnings': [], 'cap_kg_week': round(w * W_LOSE_MAX_PCT, 2)}
        gdate = user.goal_date if (user.goal_date and user.goal_date >= date.today()) else None
        expired = bool(user.goal_date and user.goal_date < date.today())
        goal = user.weight_goal_kg
        if not goal:
            return plan
        if user.birth_year and (datetime.now().year - user.birth_year) < 18:
            plan['warnings'].append("Sotto i 18 anni non propongo piani di dimagrimento: parlane con il medico o il pediatra.")
            plan['blocked'] = True
            return plan
        h = user.height_cm
        bmi = w / ((h / 100) ** 2) if h else None
        direction = 'lose' if goal < w - 0.2 else 'gain' if goal > w + 0.2 else 'maintain'
        plan['direction'] = direction
        plan['bmi'] = round(bmi, 1) if bmi else None

        if h:
            min_goal = round(W_MIN_BMI_GOAL * (h / 100) ** 2, 1)
            plan['min_goal_kg'] = min_goal
            if goal < min_goal:
                plan['warnings'].append(f"L'obiettivo di {goal:g} kg e' troppo basso per la tua altezza (BMI sotto {W_MIN_BMI_GOAL:g}). Il minimo che propongo e' {min_goal:g} kg.")
                plan['suggested_goal_kg'] = min_goal
                plan['blocked'] = True
                return plan
        if direction == 'lose' and bmi is not None and bmi < 18.5:
            plan['warnings'].append("Il tuo peso e' gia' basso: non propongo un piano di dimagrimento. Se vuoi, parlane con il medico.")
            plan['blocked'] = True
            return plan

        cap_pct = W_LOSE_MAX_PCT if direction == 'lose' else W_GAIN_MAX_PCT
        def_pct = W_LOSE_DEFAULT_PCT if direction == 'lose' else W_GAIN_DEFAULT_PCT
        cap = w * cap_pct
        plan['cap_kg_week'] = round(cap, 2)
        rate = user.goal_rate if user.goal_rate else w * def_pct
        if direction == 'maintain':
            rate = 0
        elif rate > cap:
            rate = cap
            plan['warnings'].append(f"Ho limitato il ritmo a {cap:.2f} kg a settimana: oltre non e' sicuro.")

        if gdate and direction != 'maintain':
            weeks = max(0.1, (gdate - date.today()).days / 7)
            needed = abs(w - goal) / weeks
            if needed > cap:
                earliest = date.today() + timedelta(days=round(abs(w - goal) / cap * 7))
                plan['warnings'].append(f"Entro il {gdate.strftime('%d/%m/%Y')} servirebbero {needed:.2f} kg a settimana: troppo. "
                                        f"La data piu' vicina sicura e' circa il {earliest.strftime('%d/%m/%Y')}.")
                plan['earliest_date'] = earliest.isoformat()
                rate = cap
            else:
                rate = needed

        if direction in ('lose', 'gain'):
            opts = []
            for label, frac in (('Tranquillo', 0.35), ('Equilibrato', 0.6), ('Deciso', 0.85)):
                r_o = round(cap * frac, 2)
                if r_o >= 0.05:
                    opts.append({'label': label, 'rate_kg_week': r_o, 'weeks': round(abs(w - goal) / r_o, 1),
                                 'date': (date.today() + timedelta(days=round(abs(w - goal) / r_o * 7))).isoformat()})
            plan['options'] = opts
        
        if expired and direction != 'maintain':
            nr = max(cap * 0.7, 0.05)
            plan['warnings'].append(f"La data che avevi scelto ({user.goal_date.strftime('%d/%m/%Y')}) e' passata: scegline una nuova. Con un ritmo sicuro (circa {nr:.2f} kg a settimana) arrivi verso il {(date.today() + timedelta(days=round(abs(w - goal) / nr * 7))).strftime('%d/%m/%Y')}.")
        # verdetto chiaro: ce la fai?
        needed_v = None
        if direction != 'maintain':
            if gdate:
                weeks_v = max(0.1, (gdate - date.today()).days / 7)
                needed_v = abs(w - goal) / weeks_v
                ratio = needed_v / cap if cap else 9
                earliest_v = date.today() + timedelta(days=round(abs(w - goal) / cap * 7)) if cap else None
                rb = round(cap * 0.7, 2)
                eta_b = (date.today() + timedelta(days=round(abs(w - goal) / rb * 7))) if rb > 0.05 else None
                gain_days = (gdate - eta_b).days if eta_b else 0
                if ratio <= 0.35 and gain_days >= 10:
                    level = 'easy'
                    text = (f"Obiettivo poco ambizioso: bastano {needed_v:.2f} kg a settimana (il massimo sicuro per te e' {cap:.2f}). "
                            f"Se vuoi puoi azzardare di piu': a {rb:.2f} kg a settimana arrivi a {goal:g} kg il {eta_b.strftime('%d/%m/%Y')}, "
                            f"{gain_days} giorni prima della tua data, restando nei limiti sicuri.")
                elif ratio <= 0.6:
                    level, text = 'ok', f"Si', e' fattibile: servono circa {needed_v:.2f} kg a settimana e il massimo sicuro per te e' {cap:.2f}."
                elif ratio <= 0.85:
                    level, text = 'hard', f"Impegnativo ma fattibile: servono {needed_v:.2f} kg a settimana, il massimo sicuro per te e' {cap:.2f}. Serve costanza ogni settimana."
                elif ratio <= 1.0:
                    level, text = 'veryhard', f"Sara' molto dura: servono {needed_v:.2f} kg a settimana, praticamente il massimo sicuro ({cap:.2f}). Zero margine d'errore: ogni settimana deve andare bene."
                else:
                    level, text = 'no', f"No: servirebbero {needed_v:.2f} kg a settimana, oltre il massimo sicuro ({cap:.2f}). La prima data realistica e' il {earliest_v.strftime('%d/%m/%Y')}."
                plan['verdict'] = {'level': level, 'text': text, 'needed_kg_week': round(needed_v, 2)}
            elif rate > 0.01:
                eta_v = date.today() + timedelta(days=round(abs(w - goal) / rate * 7))
                extra = ''
                if rate < cap * 0.35 and cap * 0.7 > rate + 0.05:
                    rb2 = round(cap * 0.7, 2)
                    extra = f" Se vuoi puoi azzardare di piu': a {rb2:.2f} kg a settimana (ancora sicuro) arrivi il {(date.today() + timedelta(days=round(abs(w - goal) / rb2 * 7))).strftime('%d/%m/%Y')}."
                plan['verdict'] = {'level': 'info', 'text': f"A {rate:.2f} kg a settimana arrivi a {goal:g} kg verso il {eta_v.strftime('%d/%m/%Y')}.{extra} Metti una data se vuoi sapere se ce la fai."}
        
        tdee, src = _tdee(user, w)
        if not tdee:
            miss = [n for n, v in (('altezza', user.height_cm), ('sesso', user.sex), ('anno di nascita', user.birth_year)) if not v]
            plan['missing'] = miss
            plan['warnings'].append(("Mancano: " + ', '.join(miss) + ". Impostali nel Profilo, sotto Dati personali: il piano si calcola da solo.") if miss else "Non riesco a stimare il fabbisogno: sincronizza il Garmin o ricontrolla i dati.")
            plan['rate_kg_week'] = round(rate, 2)
            return plan

        bmr = _bmr(user, w)
        delta = rate * 7700 / 7
        if direction == 'lose':
            floor = max(bmr or 0, W_MIN_KCAL.get(user.sex, 1500))
            target = max(tdee - delta, floor, tdee * (1 - W_MAX_DEFICIT_PCT))
            rate_eff = (tdee - target) * 7 / 7700
            if rate_eff < rate - 0.02:
                plan['warnings'].append("Per restare sicuro il deficit e' limitato: il calo reale sara' piu' lento del ritmo richiesto.")
        elif direction == 'gain':
            target = tdee + delta
            rate_eff = (target - tdee) * 7 / 7700
        else:
            target, rate_eff = tdee, 0.0
        target = round(target / 10) * 10

        coef = 1.5 if direction == 'maintain' else 1.8
        protein = round(min(w * coef, w * 2.0))
        fat = round(max(w * 0.7, 0.25 * target / 9))
        carbs = max(50, round((target - 4 * protein - 9 * fat) / 4))

        for o in plan.get('options', []):
            if direction == 'lose':
                k = max(tdee - o['rate_kg_week'] * 7700 / 7, max(bmr or 0, W_MIN_KCAL.get(user.sex, 1500)), tdee * (1 - W_MAX_DEFICIT_PCT))
            else:
                k = tdee + o['rate_kg_week'] * 7700 / 7
            o['calories'] = int(round(k / 10) * 10)
        plan.update({
            'ok': True, 'tdee': tdee, 'tdee_source': src, 'calories': int(target),
            'protein': protein, 'fat': fat, 'carbs': carbs,
            'rate_kg_week': round(rate_eff, 2), 'rate_pct': round(rate_eff / w * 100, 2),
            'weeks_to_goal': round(abs(w - goal) / rate_eff, 1) if rate_eff > 0.01 else None,
        })
        if direction == 'lose' and gdate:
            v0 = plan.get('verdict')
            safe_max = (tdee - max(floor, tdee * (1 - W_MAX_DEFICIT_PCT))) * 7 / 7700
            if v0 and v0.get('level') in ('ok', 'hard', 'veryhard') and v0.get('needed_kg_week') and 0.05 < safe_max < cap:
                nv = v0['needed_kg_week']
                r2 = nv / safe_max
                if r2 <= 0.6:
                    lvl, txt = 'ok', f"Si', e' fattibile: servono circa {nv:.2f} kg a settimana e il massimo sicuro per te e' {safe_max:.2f}."
                elif r2 <= 0.85:
                    lvl, txt = 'hard', f"Impegnativo ma fattibile: servono {nv:.2f} kg a settimana, il massimo sicuro per te e' {safe_max:.2f}. Serve costanza ogni settimana."
                else:
                    lvl, txt = 'veryhard', f"Sara' molto dura: servono {nv:.2f} kg a settimana, praticamente il massimo sicuro ({safe_max:.2f}). Zero margine d'errore: ogni settimana deve andare bene."
                plan['verdict'] = {'level': lvl, 'text': txt, 'needed_kg_week': nv}
        if direction == 'lose':
            deficit = int(round(tdee - target))
            pct = round(deficit / tdee * 100) if tdee else 0
            plan['effort'] = {'deficit_kcal': deficit, 'deficit_pct': pct}
            v2 = plan.get('verdict')
            if v2 and v2.get('level') in ('hard', 'veryhard') and deficit > 0:
                v2['text'] += f" Vuol dire circa {deficit} kcal in meno al giorno rispetto al tuo fabbisogno ({pct}%)."
        v = plan.get('verdict')
        days_left = (gdate - date.today()).days if gdate else 999
        if v and v.get('needed_kg_week') and direction in ('lose', 'gain') and rate_eff < v['needed_kg_week'] - 0.03:
            # non arrivi in data nemmeno al massimo che posso proporti in sicurezza
            if rate_eff > 0.05:
                earliest_r = date.today() + timedelta(days=round(abs(w - goal) / rate_eff * 7))
                tail = f" La prima data realistica e' il {earliest_r.strftime('%d/%m/%Y')}."
                plan['earliest_date'] = earliest_r.isoformat()
            else:
                tail = ''
            plan['verdict'] = {'level': 'no', 'needed_kg_week': v['needed_kg_week'],
                               'text': (f"No, impossibile: {'entro oggi' if days_left <= 0 else f'in {days_left} giorni'} dovresti cambiare di {abs(w - goal):.1f} kg. In sicurezza il massimo e' circa {rate_eff:.2f} kg a settimana.{tail}"
                                        if days_left <= 14 else f"No: servirebbero {v['needed_kg_week']:.2f} kg a settimana, ma in sicurezza (minimo di calorie, deficit massimo) arrivo a circa {rate_eff:.2f}.{tail}")}
        if plan['weeks_to_goal']:
            plan['date_at_plan'] = (date.today() + timedelta(days=round(plan['weeks_to_goal'] * 7))).isoformat()
        return plan

    def _weight_track(user, rows, trend, plan):
        """'Come va' rispetto al percorso previsto: dalle pesate dice se sei in anticipo, in linea o indietro."""
        goal = user.weight_goal_kg
        if not goal or not rows:
            return None
        w = trend[-1]
        # punto di partenza: quello memorizzato, altrimenti la pesata piu' vecchia degli ultimi 90 giorni
        start_w, start_d = user.goal_start_kg, user.goal_start_date
        if not start_w or not start_d:
            old = [(r, trend[i]) for i, r in enumerate(rows) if r.date >= date.today() - timedelta(days=90)]
            if not old:
                return None
            start_d, start_w = old[0][0].date, old[0][1]
        total = goal - start_w
        if abs(total) < 0.3:
            return {'status': 'on_track', 'label': 'Obiettivo raggiunto o vicinissimo', 'pct_done': 100, 'start_kg': round(start_w, 1),
                    'expected_kg': round(w, 1), 'delta_kg': 0, 'message': 'Sei praticamente al tuo obiettivo: ora conta mantenere.'}
        done = w - start_w
        pct = max(0, min(100, round(done / total * 100)))
        since = [r for r in rows if r.date >= start_d]
        days_elapsed = (date.today() - start_d).days
        res = {'start_kg': round(start_w, 1), 'start_date': start_d.isoformat(), 'pct_done': pct, 'days_elapsed': days_elapsed}
        if len(since) < 3 or days_elapsed < 7:
            res.update({'status': 'too_early', 'label': 'Troppo presto', 'expected_kg': None, 'delta_kg': None,
                        'message': 'Servono ancora qualche giorno e almeno 3 pesate per dirti come stai andando.'})
            return res
        # peso atteso oggi sul percorso
        if user.goal_date and user.goal_date > start_d:
            frac = min(1.0, days_elapsed / (user.goal_date - start_d).days)
            expected = start_w + total * frac
        else:
            rate = (plan or {}).get('rate_kg_week') or user.goal_rate or 0
            expected = start_w + (1 if total > 0 else -1) * min(abs(total), rate * days_elapsed / 7)
        behind = (w - expected) if total < 0 else (expected - w)     # positivo = indietro
        tol = max(0.4, 0.004 * w)
        if behind < -tol:
            status, label = 'ahead', 'In anticipo'
        elif behind <= tol:
            status, label = 'on_track', 'In linea'
        elif behind <= 2.5 * tol:
            status, label = 'slightly_behind', 'Un po\' indietro'
        else:
            status, label = 'behind', 'Indietro'
        rate_obs, se_obs = _observed_rate(rows)
        res.update({'status': status, 'label': label, 'expected_kg': round(expected, 1), 'delta_kg': round(w - expected, 1),
                    'observed_rate': round(rate_obs, 2) if rate_obs is not None else None})
        # cosa serve da qui alla data, e dove arrivi al ritmo attuale
        cap = (plan or {}).get('cap_kg_week') or round(w * W_LOSE_MAX_PCT, 2)
        eta = None
        if rate_obs is not None and abs(rate_obs) > 0.03 and ((goal < w and rate_obs < 0) or (goal > w and rate_obs > 0)):
            eta = date.today() + timedelta(days=round(abs(w - goal) / abs(rate_obs) * 7))
            res['eta_date'] = eta.isoformat()
            wk = abs(w - goal) / abs(rate_obs)
            spread = min(max((1.5 * se_obs / abs(rate_obs)) if se_obs else 0.25, 0.15), 0.6)
            res['forecast'] = {'date': eta.isoformat(), 'rate_kg_week': round(rate_obs, 2),
                               'date_early': (date.today() + timedelta(days=round(wk * (1 - spread) * 7))).isoformat(),
                               'date_late': (date.today() + timedelta(days=round(wk * (1 + spread) * 7))).isoformat()}
        msg = {'ahead': f"Vai meglio del previsto: sei a {w:.1f} kg e il percorso indicava {expected:.1f}. Non correre: il ritmo sicuro e' quello che mantieni.",
               'on_track': f"In linea con il percorso: sei a {w:.1f} kg, previsti {expected:.1f}. Continua cosi'.",
               'slightly_behind': f"Un po' indietro: sei a {w:.1f} kg, il percorso indicava {expected:.1f}. Niente drammi, il peso oscilla: guarda la tendenza delle prossime 2 settimane.",
               'behind': f"Sei indietro di circa {abs(w - expected):.1f} kg rispetto al percorso ({w:.1f} contro {expected:.1f})."}[status]
        if status in ('slightly_behind', 'behind') and user.goal_date:
            weeks_left = max(0.1, (user.goal_date - date.today()).days / 7)
            needed = abs(w - goal) / weeks_left
            res['needed_rate'] = round(needed, 2)
            if needed > cap:
                later = date.today() + timedelta(days=round(abs(w - goal) / cap * 7))
                msg += f" Per arrivare entro la data servirebbero {needed:.2f} kg a settimana, oltre il massimo sicuro ({cap:.2f}): conviene spostare la data verso il {later.strftime('%d/%m/%Y')}."
            else:
                msg += f" Per restare in data servono ora {needed:.2f} kg a settimana (massimo sicuro {cap:.2f})."
        if rate_obs is not None and abs(rate_obs) <= 0.03 and status in ('slightly_behind', 'behind'):
            msg += " Il peso e' fermo da settimane: serve cambiare qualcosa (porzioni, movimento) o rivedere il piano."
        if eta:
            fc = res['forecast']
            rng = f"(fra il {date.fromisoformat(fc['date_early']).strftime('%d/%m')} e il {date.fromisoformat(fc['date_late']).strftime('%d/%m')})"
            if user.goal_date:
                diff = (eta - user.goal_date).days
                if diff > 3:
                    msg += f" A questo ritmo ({abs(rate_obs):.2f} kg a settimana) il target lo raggiungi, ma piu' in la: verso il {eta.strftime('%d/%m/%Y')} {rng}, {diff} giorni dopo la data."
                elif diff < -3:
                    msg += f" Se mantieni questo ritmo ({abs(rate_obs):.2f} kg a settimana) arrivi verso il {eta.strftime('%d/%m/%Y')} {rng}, {abs(diff)} giorni prima della data."
                else:
                    msg += f" A questo ritmo arrivi proprio verso la data: {eta.strftime('%d/%m/%Y')} {rng}."
            else:
                msg += f" A questo ritmo ({abs(rate_obs):.2f} kg a settimana) arrivi a {goal:g} kg verso il {eta.strftime('%d/%m/%Y')} {rng}."
        res['message'] = msg
        return res

    def _weight_advice(user, rows, trend, plan):
        """Dopo qualche pesata: capisce se puoi azzardare di piu', stare a regime o rallentare. Sempre nei limiti di sicurezza."""
        goal = user.weight_goal_kg
        if not goal or not plan or not plan.get('ok') or plan.get('direction') not in ('lose', 'gain'):
            return None
        w = trend[-1]
        recent = [r for r in rows if r.date >= date.today() - timedelta(days=28)]
        span = (recent[-1].date - recent[0].date).days if len(recent) >= 2 else 0
        if len(recent) < 6 or span < 14:
            return {'action': 'wait', 'title': "Servono ancora un po' di pesate", 'have': len(recent), 'need': 6,
                    'text': f"Dopo circa 6 pesate in due settimane ti dico se puoi azzardare di piu' o restare a regime. Finora ne ho {len(recent)} in {span} giorni."}
        rate_obs, se = _observed_rate(rows)
        if rate_obs is None:
            return {'action': 'wait', 'title': "Servono ancora un po' di pesate", 'have': len(recent), 'need': 6,
                    'text': "Servono pesate distribuite su almeno due settimane per leggere la tendenza."}
        sign = -1 if plan['direction'] == 'lose' else 1
        prog = rate_obs * sign                      # positivo = vai nella direzione giusta (kg a settimana)
        planned = plan.get('rate_kg_week') or 0
        cap = plan.get('cap_kg_week') or round(w * W_LOSE_MAX_PCT, 2)
        logged = len({e.date for e in FoodEntry.query.filter(FoodEntry.user_id == user.id, FoodEntry.date >= date.today() - timedelta(days=14),
                                                              FoodEntry.date < date.today()).all()})
        tdee = plan.get('tdee')
        bmr = _bmr(user, w)
        floor = max(bmr or 0, W_MIN_KCAL.get(user.sex, 1500))
        verb = 'perdendo' if plan['direction'] == 'lose' else 'prendendo'
        out = {'action': 'steady', 'observed_rate': round(prog, 2), 'planned_rate': round(planned, 2), 'cap': round(cap, 2), 'days_logged': logged}

        def suggest(rate):
            rate = round(min(rate, cap * 0.85), 2)
            if tdee:
                if plan['direction'] == 'lose':
                    k = max(tdee - rate * 1100, floor, tdee * (1 - W_MAX_DEFICIT_PCT))
                else:
                    k = tdee + rate * 1100
                out['suggested_kcal'] = int(round(k / 10) * 10)
            out['suggested_rate'] = rate
            if rate > 0.05:
                out['eta_new'] = (date.today() + timedelta(days=round(abs(w - goal) / rate * 7))).isoformat()
            return rate

        if prog > cap * 1.15:
            r2 = suggest(cap * 0.7)
            out.update({'action': 'ease', 'title': 'Stai andando troppo in fretta',
                        'text': f"Stai {verb} circa {abs(rate_obs):.2f} kg a settimana: oltre il massimo sicuro ({cap:.2f}). Rallenta a circa {r2:.2f} kg a settimana: perdi meno muscolo e tieni piu' energia."})
        elif prog < -0.05:
            out.update({'action': 'recheck', 'title': 'Il peso va nella direzione opposta',
                        'text': ("Il peso sale invece di scendere" if plan['direction'] == 'lose' else "Il peso scende invece di salire") +
                                f" (circa {abs(rate_obs):.2f} kg a settimana). Controlla di aver registrato tutti i pasti" +
                                (f" (negli ultimi 14 giorni ne hai registrati {logged} giorni)" if logged < 12 else "") + " e che le pesate siano fatte alla stessa ora."})
        elif prog < max(0.1 * planned, 0.04):
            if logged < 9:
                out.update({'action': 'recheck', 'title': 'Registra piu\' pasti per capire',
                            'text': f"Il peso e' praticamente fermo, ma negli ultimi 14 giorni hai registrato i pasti solo {logged} giorni: senza dati non posso dire se mangi di piu' di quanto pensi o se il metabolismo si e' adattato."})
            elif planned >= cap * 0.8:
                out.update({'action': 'steady', 'title': 'Peso fermo, ma sei gia\' al massimo sicuro',
                            'text': "Il peso non si muove da un paio di settimane e il tuo ritmo e' gia' vicino al massimo sicuro: non spingere oltre. Controlla porzioni e movimento, dai tempo altre 2 settimane e, se serve, sposta la data."})
            else:
                r2 = suggest(min(cap * 0.8, planned + 0.15))
                out.update({'action': 'push', 'title': 'Puoi azzardare un po\' di piu\'',
                            'text': f"Il peso e' fermo con il ritmo attuale ({planned:.2f} kg a settimana) e hai registrato i pasti. Puoi spingere un po' di piu': circa {r2:.2f} kg a settimana, restando sotto il massimo sicuro ({cap:.2f})."})
        elif prog >= 0.8 * planned and prog <= 1.2 * planned:
            if planned < cap * 0.6 and logged >= 9:
                r2 = suggest(max(planned * 1.4, planned + 0.1))
                out.update({'action': 'push', 'title': 'Vai a regime: puoi azzardare di piu\'',
                            'text': f"Stai andando esattamente come previsto ({abs(rate_obs):.2f} kg a settimana) e hai margine: puoi alzare a circa {r2:.2f} kg a settimana (il massimo sicuro e' {cap:.2f})."})
            else:
                out.update({'action': 'steady', 'title': 'Sei a regime',
                            'text': f"Stai {verb} {abs(rate_obs):.2f} kg a settimana, come da piano. Tieni questo ritmo: e' quello che si mantiene."})
        elif prog > 1.2 * planned:
            out.update({'action': 'steady', 'title': 'Vai piu\' veloce del previsto',
                        'text': f"Stai {verb} {abs(rate_obs):.2f} kg a settimana, piu' del piano ({planned:.2f}). Va bene finche' ti senti in forze: non serve spingere, e se sei stanco rallenta."})
        elif logged < 9:
            out.update({'action': 'recheck', 'title': "Registra piu' pasti per capire",
                        'text': f"Stai {verb} {abs(rate_obs):.2f} kg a settimana contro {planned:.2f} previsti, ma negli ultimi 14 giorni hai registrato i pasti solo {logged} giorni: con piu' dati capisco se serve spingere o solo pazientare."})
        elif prog < 0.5 * planned:
            out.update({'action': 'recheck', 'title': 'Scende meno del previsto',
                        'text': f"Stai {verb} {abs(rate_obs):.2f} kg a settimana contro {planned:.2f} previsti, anche se registri i pasti. Prima di spingere di piu' controlla porzioni, condimenti e bevande, e pesati sempre alla stessa ora: spesso il divario e' li'."})
        else:
            if planned < cap * 0.7:
                r2 = suggest(min(cap * 0.8, planned + 0.12))
                out.update({'action': 'push', 'title': 'Piu\' lento del piano: puoi alzare un po\'',
                            'text': f"Stai {verb} {abs(rate_obs):.2f} kg a settimana contro {planned:.2f} previsti. Puoi alzare il ritmo a circa {r2:.2f} (ancora sicuro) oppure accettare una data piu' lontana."})
            else:
                out.update({'action': 'steady', 'title': 'Un po\' piu\' lento, ma gia\' vicino al massimo',
                            'text': f"Stai {verb} {abs(rate_obs):.2f} kg a settimana contro {planned:.2f} previsti. Sei gia' vicino al massimo sicuro: meglio spostare un po' la data che spingere."})
        return out

    def _weight_summary(user):
        rows = _weight_rows(user.id)
        trend = _trend_values(rows)
        out = {
            'entries': [{'id': r.id, 'date': r.date.isoformat(), 'weight': r.weight_kg, 'trend': trend[i]} for i, r in enumerate(rows)],
            'profile': {'height_cm': user.height_cm, 'sex': user.sex, 'goal_kg': user.weight_goal_kg,
                        'goal_date': user.goal_date.isoformat() if user.goal_date else None, 'goal_rate': user.goal_rate, 'birth_year': user.birth_year,
                        'auto_plan': user.auto_plan is not False, 'calorie_goal': user.calorie_goal},
            'alerts': [], 'plan': None, 'prediction': None
        }
        if not rows:
            return out
        w = trend[-1]
        out['latest'] = rows[-1].weight_kg
        out['trend_kg'] = w
        rate, se = _observed_rate(rows)
        out['rate_kg_week'] = round(rate, 2) if rate is not None else None
        out['rate_pct'] = round(rate / w * 100, 2) if rate is not None else None
        def change(days):
            old = [r for r in rows if r.date <= date.today() - timedelta(days=days)]
            return round(w - trend[rows.index(old[-1])], 2) if old else None
        # trend settimanale: media delle pesate per settimana (lun-dom), ultime 10, con variazione sulla settimana prima
        wk = {}
        for r in rows:
            mon = r.date - timedelta(days=r.date.weekday())
            wk.setdefault(mon, []).append(r.weight_kg)
        weeks, prev = [], None
        for mon in sorted(wk)[-10:]:
            avg = round(sum(wk[mon]) / len(wk[mon]), 1)
            weeks.append({'start': mon.isoformat(), 'avg': avg, 'n': len(wk[mon]), 'delta': round(avg - prev, 1) if prev is not None else None})
            prev = avg
        out['weekly'] = weeks
        out['change_7d'] = change(7)
        out['change_28d'] = change(28)

        if rate is not None and rate < -W_ALERT_PCT * w:
            out['alerts'].append(f"Stai perdendo circa {abs(rate):.2f} kg a settimana ({abs(rate) / w * 100:.1f}%): e' troppo in fretta. "
                                 "Aumenta un po' le calorie e le proteine per non perdere muscolo.")
        h = user.height_cm
        if h and w / ((h / 100) ** 2) < 18.5:
            out['alerts'].append("Il tuo BMI e' sotto 18,5: meglio non perdere altro peso. Parlane con il medico.")

        if user.weight_goal_kg:
            plan = _weight_plan(user, w)
            out['plan'] = plan
            out['track'] = _weight_track(user, rows, trend, plan)
            out['advice'] = _weight_advice(user, rows, trend, plan)
            goal = user.weight_goal_kg
            # previsione sul ritmo REALE osservato
            if plan.get('blocked'):
                pass   # obiettivo non sicuro: nessuna previsione verso quel peso
            elif rate is not None and abs(rate) > 0.02 and ((goal < w and rate < 0) or (goal > w and rate > 0)):
                weeks = abs(w - goal) / abs(rate)
                spread = (1.5 * se / abs(rate)) if (se and abs(rate) > 0) else 0.25
                spread = min(max(spread, 0.15), 0.6)
                out['prediction'] = {
                    'weeks': round(weeks, 1),
                    'date': (date.today() + timedelta(days=round(weeks * 7))).isoformat(),
                    'date_early': (date.today() + timedelta(days=round(weeks * (1 - spread) * 7))).isoformat(),
                    'date_late': (date.today() + timedelta(days=round(weeks * (1 + spread) * 7))).isoformat(),
                }
            elif rate is not None and abs(w - goal) > 0.3:
                out['prediction'] = {'weeks': None, 'note': "Al ritmo attuale non ti stai avvicinando all'obiettivo."}
        return out

    def _weight_note(user):
        """Riga di contesto + regole di sicurezza per i coach."""
        rows = _weight_rows(user.id, 120)
        if not rows:
            return ""
        w = _trend_values(rows)[-1]
        rate, _ = _observed_rate(rows)
        parts = [f"PESO: {w:.1f} kg (tendenza)"]
        if rate is not None:
            parts.append(f"variazione {rate:+.2f} kg/settimana")
        if user.weight_goal_kg:
            parts.append(f"obiettivo {user.weight_goal_kg:g} kg")
            plan = _weight_plan(user, w)
            if plan.get('ok'):
                parts.append(f"piano {plan['calories']} kcal e {plan['protein']} g di proteine al giorno")
        try:
            sm = _weight_summary(user)
            vd = (sm.get('plan') or {}).get('verdict')
            tk = sm.get('track')
            if vd:
                parts.append('verdetto sul piano: ' + vd['text'])
            if tk and tk.get('message'):
                parts.append('come va: ' + tk['label'] + '. ' + tk['message'])
            ad = sm.get('advice')
            if ad and ad.get('text') and ad.get('action') != 'wait':
                parts.append('consiglio dal trend: ' + ad['title'] + '. ' + ad['text'])
        except Exception as e:
            print(f'weight note error: {e}')
        return ("\n\n--- PESO ---\n" + " | ".join(parts) +
                "\nREGOLE DI SICUREZZA SUL PESO: non spingere mai a perdere peso piu' in fretta dello 0,75% a settimana, "
                "mai diete estreme, digiuni o scorciatoie. Se l'utente e' ossessivo con il peso, salta pasti o parla di punirsi col cibo, "
                "rispondi con calore e suggerisci di parlarne con un medico o uno psicologo. Dr.ssa Lou e' il coach giusto per questi temi.")

    def _auto_apply_plan(user):
        """Se l'utente ha un obiettivo di peso e il piano e' calcolabile, aggiorna da solo gli obiettivi del Food.
        Si adatta a ogni pesata, ma solo se la differenza e' di almeno 50 kcal (evita oscillazioni inutili).
        Ritorna le calorie impostate, oppure None se non ha cambiato niente."""
        if user.auto_plan is False or not user.weight_goal_kg:
            return None
        rows = _weight_rows(user.id, 120)
        if not rows:
            return None
        plan = _weight_plan(user, _trend_values(rows)[-1])
        if not plan.get('ok'):
            return None
        first_time = user.calorie_goal is None
        if not first_time and abs(plan['calories'] - (user.calorie_goal or 0)) < 50 and user.protein_goal == plan['protein']:
            return None
        user.calorie_goal = plan['calories']
        user.protein_goal = plan['protein']
        user.carbs_goal = plan['carbs']
        user.fat_goal = plan['fat']
        db.session.commit()
        return plan['calories']

    @app.route('/api/weight/summary', methods=['GET'])
    @token_required
    def weight_summary(current_user):
        return jsonify(_weight_summary(current_user))

    @app.route('/api/weight', methods=['POST'])
    @token_required
    def weight_add(current_user):
        data = request.get_json() or {}
        try:
            kg = float(str(data.get('weight_kg')).replace(',', '.'))
        except (TypeError, ValueError):
            return jsonify({'error': 'Peso non valido'}), 400
        if not (30 <= kg <= 300):
            return jsonify({'error': 'Il peso deve essere fra 30 e 300 kg'}), 400
        d = date.today()
        if data.get('date'):
            try:
                d = datetime.strptime(data['date'], '%Y-%m-%d').date()
            except Exception:
                pass
        if d > date.today():
            return jsonify({'error': 'La data non puo\' essere nel futuro'}), 400
        row = WeightEntry.query.filter_by(user_id=current_user.id, date=d).first()
        if row:
            row.weight_kg = round(kg, 1)
        else:
            db.session.add(WeightEntry(user_id=current_user.id, date=d, weight_kg=round(kg, 1)))
        db.session.commit()
        return jsonify({'success': True, 'plan_applied': _auto_apply_plan(current_user)})

    @app.route('/api/weight/<int:entry_id>', methods=['DELETE'])
    @token_required
    def weight_delete(current_user, entry_id):
        row = WeightEntry.query.filter_by(id=entry_id, user_id=current_user.id).first()
        if row:
            db.session.delete(row)
            db.session.commit()
        return jsonify({'success': True})

    @app.route('/api/weight/profile', methods=['PUT'])
    @token_required
    def weight_profile(current_user):
        data = request.get_json() or {}
        if 'height_cm' in data:
            h = _num(data.get('height_cm'), 0, 250, 0)
            current_user.height_cm = int(h) if 120 <= h <= 230 else None
        if data.get('sex') in ('m', 'f'):
            current_user.sex = data['sex']
        if data.get('birth_year'):
            by = int(_num(data.get('birth_year'), 0, 3000, 0))
            if 1920 <= by <= datetime.now().year - 10:
                current_user.birth_year = by
        if 'goal_kg' in data:
            g = _num(data.get('goal_kg'), 0, 300, 0)
            new_goal = round(g, 1) if 30 <= g <= 300 else None
            if new_goal is None:
                current_user.goal_start_kg = None      # obiettivo tolto: si azzera anche il punto di partenza del percorso
                current_user.goal_start_date = None
            elif new_goal != current_user.weight_goal_kg or not current_user.goal_start_date:
                rws = _weight_rows(current_user.id, 120)
                current_user.goal_start_kg = _trend_values(rws)[-1] if rws else None
                current_user.goal_start_date = date.today() if rws else None
            current_user.weight_goal_kg = new_goal
        date_warning = None
        if 'goal_date' in data:
            try:
                gd = datetime.strptime(data['goal_date'], '%Y-%m-%d').date() if data.get('goal_date') else None
            except Exception:
                gd = None
            if gd and gd < date.today():
                date_warning = "La data scelta e' gia' passata: scegline una futura."
                gd = None
            current_user.goal_date = gd
        if 'goal_rate' in data:
            r = _num(data.get('goal_rate'), 0, 2, 0)
            current_user.goal_rate = round(r, 2) if r > 0 else None
        if 'auto_plan' in data:
            current_user.auto_plan = bool(data['auto_plan'])
        db.session.commit()
        applied = _auto_apply_plan(current_user)
        out = _weight_summary(current_user)
        out['plan_applied'] = applied
        out['date_warning'] = date_warning
        return jsonify(out)

    @app.route('/api/weight/import-garmin', methods=['POST'])
    @token_required
    def weight_import_garmin(current_user):
        """Importa da Garmin altezza, sesso, anno di nascita e pesate (bilancia Garmin).
        Riempie SOLO cio' che manca: non sovrascrive mai dati inseriti a mano."""
        if not current_user.garmin_email:
            return jsonify({'error': 'Account Garmin non collegato'}), 400
        from garminconnect import Garmin
        try:
            pw = current_user.get_garmin_password(app.config['ENCRYPTION_KEY'])
            client = Garmin(current_user.garmin_email, pw)
            client.login()
        except Exception as e:
            return jsonify({'error': f'Login Garmin fallito: {str(e)}'}), 400

        result = {'height_cm': None, 'sex': None, 'birth_year': None, 'weights_added': 0, 'notes': []}

        try:
            prof = client.get_user_profile() or {}
            ud = prof.get('userData') if isinstance(prof.get('userData'), dict) else prof
            h = ud.get('height')
            if not current_user.height_cm and h:
                h = float(h)
                if 120 <= h <= 230:
                    current_user.height_cm = int(round(h)); result['height_cm'] = current_user.height_cm
            g = str(ud.get('gender') or '').upper()
            if not current_user.sex and g in ('MALE', 'FEMALE'):
                current_user.sex = 'm' if g == 'MALE' else 'f'; result['sex'] = current_user.sex
            bd = str(ud.get('birthDate') or '')[:4]
            if not current_user.birth_year and bd.isdigit() and 1900 < int(bd) <= datetime.now().year - 10:
                current_user.birth_year = int(bd); result['birth_year'] = current_user.birth_year
        except Exception as e:
            result['notes'].append('Profilo Garmin non letto')
            print(f"Garmin profile error: {e}")

        try:
            start = date.today() - timedelta(days=180)
            data = client.get_weigh_ins(start.isoformat(), date.today().isoformat()) or {}
            existing = {r.date for r in _weight_rows(current_user.id, 400)}
            for day in (data.get('dailyWeightSummaries') or []):
                try:
                    d = datetime.strptime(str(day.get('summaryDate'))[:10], '%Y-%m-%d').date()
                except Exception:
                    continue
                latest = day.get('latestWeight') or {}
                grams = latest.get('weight')
                if not grams or d in existing or d > date.today():
                    continue
                kg = float(grams) / 1000 if float(grams) > 1000 else float(grams)
                if 30 <= kg <= 300:
                    db.session.add(WeightEntry(user_id=current_user.id, date=d, weight_kg=round(kg, 1)))
                    existing.add(d); result['weights_added'] += 1
            if result['weights_added'] == 0:
                result['notes'].append('Nessuna nuova pesata trovata su Garmin (serve una bilancia Garmin o pesate inserite in Garmin Connect)')
        except Exception as e:
            result['notes'].append('Pesate Garmin non lette')
            print(f"Garmin weigh-ins error: {e}")

        db.session.commit()
        result['plan_applied'] = _auto_apply_plan(current_user)
        return jsonify({'success': True, **result})

    @app.route('/api/weight/preview', methods=['POST'])
    @token_required
    def weight_preview(current_user):
        """Calcola verdetto, previsione e calorie per un obiettivo IPOTETICO, senza salvare niente."""
        from types import SimpleNamespace
        rows = _weight_rows(current_user.id, 120)
        if not rows:
            return jsonify({'error': 'Inserisci prima almeno una pesata'}), 400
        data = request.get_json() or {}
        g = _num(data.get('goal_kg'), 0, 300, 0)
        if not (30 <= g <= 300):
            return jsonify({'error': 'Peso obiettivo non valido'}), 400
        gd = None
        if data.get('goal_date'):
            try:
                gd = datetime.strptime(data['goal_date'], '%Y-%m-%d').date()
            except Exception:
                gd = None
        rate = _num(data.get('goal_rate'), 0, 2, 0)
        sim = SimpleNamespace(id=current_user.id, height_cm=current_user.height_cm, sex=current_user.sex, birth_year=current_user.birth_year,
                              weight_goal_kg=round(g, 1), goal_date=gd, goal_rate=(round(rate, 2) if rate > 0 else None))
        w = _trend_values(rows)[-1]
        plan = _weight_plan(sim, w)
        return jsonify({'current_kg': round(w, 1), 'goal_kg': round(g, 1), 'plan': plan,
                        'missing': [n for n, v in (('altezza', current_user.height_cm), ('sesso', current_user.sex), ('anno di nascita', current_user.birth_year)) if not v]})

    @app.route('/api/weight/apply-plan', methods=['POST'])
    @token_required
    def weight_apply_plan(current_user):
        """Imposta gli obiettivi calorie/macro del Food in base al piano (che e' gia' dentro i limiti di sicurezza)."""
        rows = _weight_rows(current_user.id, 120)
        if not rows:
            return jsonify({'error': 'Inserisci prima il tuo peso'}), 400
        plan = _weight_plan(current_user, _trend_values(rows)[-1])
        if not plan.get('ok'):
            return jsonify({'error': (plan.get('warnings') or ['Piano non disponibile'])[0]}), 400
        current_user.calorie_goal = plan['calories']
        current_user.protein_goal = plan['protein']
        current_user.carbs_goal = plan['carbs']
        current_user.fat_goal = plan['fat']
        current_user.auto_plan = True
        db.session.commit()
        return jsonify({'success': True, 'calories': plan['calories'], 'protein': plan['protein'], 'carbs': plan['carbs'], 'fat': plan['fat']})

    # ========== RELAX (Sakura): sessioni, statistiche, contesto ==========

    RELAX_KINDS = ('calma', 'box', 'sonno', 'suoni', 'ancoraggio', 'viaggio')

    def _relax_stats(user_id):
        since = datetime.utcnow() - timedelta(days=7)
        rows = RelaxSession.query.filter(RelaxSession.user_id == user_id, RelaxSession.created_at >= since).all()
        deltas = [r.stress_before - r.stress_after for r in rows if r.stress_before and r.stress_after]
        return {
            'count': len(rows),
            'minutes': round(sum(r.minutes or 0 for r in rows)),
            'avg_delta': round(sum(deltas) / len(deltas), 1) if deltas else None,
            'avg_before': round(sum(r.stress_before for r in rows if r.stress_before) / max(1, len([r for r in rows if r.stress_before])), 1) if any(r.stress_before for r in rows) else None,
            'avg_after': round(sum(r.stress_after for r in rows if r.stress_after) / max(1, len([r for r in rows if r.stress_after])), 1) if any(r.stress_after for r in rows) else None,
        }

    def _relax_note(user, coach):
        """Contesto relax per Sakura e Lou + regole per ipnosi rilassante e simbologia esoterica."""
        if coach not in ('sakura', 'lou'):
            return ""
        st = _relax_stats(user.id)
        parts = []
        if st['count']:
            line = f"RELAX ultimi 7 giorni: {st['count']} sessioni, {st['minutes']} minuti"
            if st['avg_delta'] is not None:
                line += f", stress percepito in media {st['avg_before']} -> {st['avg_after']} su 5"
            parts.append(line)
        txt = ("\n\n--- RELAX ---\n" + "\n".join(parts) if parts else "")
        if coach == 'sakura':
            txt += ("\nSESSIONI GUIDATE (ipnosi rilassante, yoga nidra, visualizzazioni, rituali): usa un linguaggio ipnotico e lento "
                    "('immagina', 'lascia che', 'ad ogni respiro'), con pause [PAUSA:n] come nelle meditazioni. "
                    "L'ipnosi e' una tecnica di rilassamento, non una terapia: niente promesse mediche o di guarigione. "
                    "Gli elementi esoterici (luna, chakra, elementi, cristalli, campane) vanno presentati come immaginazione e simbolo, "
                    "mai come energia o poteri reali. All'inizio ricorda in una riga di non ascoltare mentre si guida o si e' in una situazione che richiede attenzione. "
                    "Per dormire non dare istruzioni di risveglio e chiudi lasciando andare nel sonno; per rigenerare chiudi con un risveglio graduale, positivo e con energia. "
                    "Se l'utente sembra in forte disagio, trauma o ha pensieri di farsi del male, interrompi la sessione e rispondi con calore, suggerendo aiuto professionale.")
        return txt

    @app.route('/api/relax', methods=['GET'])
    @token_required
    def relax_list(current_user):
        rows = RelaxSession.query.filter_by(user_id=current_user.id).order_by(RelaxSession.created_at.desc()).limit(15).all()
        return jsonify({
            'sessions': [{'id': r.id, 'kind': r.kind, 'minutes': r.minutes, 'before': r.stress_before, 'after': r.stress_after,
                          'at': r.created_at.isoformat() + 'Z'} for r in rows],
            'week': _relax_stats(current_user.id)
        })

    @app.route('/api/relax', methods=['POST'])
    @token_required
    def relax_add(current_user):
        data = request.get_json() or {}
        kind = data.get('kind')
        if kind not in RELAX_KINDS:
            return jsonify({'error': 'Tipo di sessione non valido'}), 400
        def rate(v):
            try:
                v = int(v)
            except (TypeError, ValueError):
                return None
            return v if 1 <= v <= 5 else None
        minutes = _num(data.get('minutes'), 0, 240, 0)
        if minutes < 0.5:
            return jsonify({'error': 'Sessione troppo breve per essere registrata'}), 400
        db.session.add(RelaxSession(user_id=current_user.id, kind=kind, minutes=round(minutes, 1),
                                    stress_before=rate(data.get('before')), stress_after=rate(data.get('after'))))
        db.session.commit()
        return jsonify({'success': True, 'week': _relax_stats(current_user.id)})

    # ========== VERSIONE (per avvisare l'app aperta che c'e' un aggiornamento) ==========
    import uuid as _uuid
    BOOT_ID = _uuid.uuid4().hex[:8]
    
    @app.route('/api/version', methods=['GET'])
    def app_version():
        sha = (os.environ.get('RAILWAY_GIT_COMMIT_SHA') or '')[:7]
        resp = jsonify({'version': sha or BOOT_ID})
        resp.headers['Cache-Control'] = 'no-store'
        return resp
    
    # ========== FOOD: FOTO PIATTO (visione) + STATISTICHE ==========

    _photo_calls = {}  # user_id -> [timestamp] (limite di costo: 60 analisi/ora)

    def _num(v, lo, hi, default=0.0):
        try:
            x = float(v)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, x))

    # ========== MENU DEL RISTORANTE: cosa ordinare, secondo dieta, cosa hai mangiato e cosa ti resta ==========

    def _menu_context(user):
        """Tutto quello che serve per scegliere dal menu: dieta, cosa ha mangiato oggi, quanto resta, che pasto e' adesso."""
        now = _local_now()
        hf = now.hour + now.minute / 60
        foods = FoodEntry.query.filter_by(user_id=user.id, date=date.today()).all()
        eaten = sum(e.calories or 0 for e in foods)
        e_prot = sum(e.protein or 0 for e in foods)
        goal = user.calorie_goal or 2000
        prot_goal = user.protein_goal or 120
        remaining = max(0, goal - eaten)
        if hf < 15:
            meal, share = 'pranzo', 0.55
        elif hf < 17.5:
            meal, share = 'spuntino', 0.30
        else:
            meal, share = 'cena', 0.95
        budget = round(remaining * share / 10) * 10
        diet = user.diet or 'omnivore'
        diet_label = {'omnivore': 'onnivoro', 'pescatarian': 'pescetariano', 'vegetarian': 'vegetariano', 'vegan': 'vegano'}.get(diet, 'onnivoro')
        plan_line = ''
        try:
            rows = _weight_rows(user.id, 120)
            if rows and user.weight_goal_kg:
                pl = _weight_plan(user, _trend_values(rows)[-1])
                if pl.get('ok'):
                    plan_line = {'lose': 'Sta dimagrendo', 'gain': 'Sta cercando di aumentare', 'maintain': 'Mantiene il peso'}.get(pl.get('direction'), '') + f" (piano {pl['calories']} kcal al giorno)."
        except Exception as e:
            print(f"menu plan error: {e}")
        return {
            'time': now.strftime('%H:%M'), 'meal': meal, 'diet': diet, 'diet_label': diet_label,
            'restrictions': (user.food_restrictions or '').strip(),
            'eaten_kcal': eaten, 'eaten_protein': round(e_prot), 'goal_kcal': goal, 'goal_protein': prot_goal,
            'remaining_kcal': remaining, 'remaining_protein': max(0, round(prot_goal - e_prot)),
            'budget_kcal': budget, 'eaten_items': [f"{e.food_name} ({e.calories or 0} kcal)" for e in foods][-8:],
            'plan': plan_line,
        }

    MENU_SYSTEM = """Sei un nutrizionista pratico che aiuta a scegliere cosa ordinare al ristorante leggendo la foto del menu. Rispondi SOLO con un oggetto JSON valido.
Formato:
{"restaurant_type": "tipo di locale in poche parole",
 "unreadable": false,
 "read_dishes": ["TRASCRIZIONE: ogni piatto che leggi davvero nel menu, nome esatto come scritto, uno per voce"],
 "recommendations": [{"name": "nome ESATTO del piatto come scritto nel menu", "translation": "traduzione in italiano se il menu e' in un'altra lingua, altrimenti vuoto",
    "fit": "ottima" | "buona" | "accettabile", "why": "perche' e' adatto a LUI, in una frase concreta",
    "est": {"kcal": numero, "protein": g, "carbs": g, "fat": g},
    "eat_fraction": 1 | 0.75 | 0.5 | 0.25 (quanta parte del piatto conviene mangiare), "portion_advice": "es. 'Mangiane 3/4: lascia 1/4 dei bordi e del formaggio, risparmi circa 150 kcal'",
    "tweaks": ["modifiche da chiedere, max 4, es. 'condimento a parte', 'senza pancetta', 'chiedi se il brodo e' vegetale'"]}],
 "nothing_good": false,
 "least_bad": null oppure un piatto con gli stessi campi di sopra (la scelta MENO PEGGIO quando niente va bene),
 "avoid": [{"name": "piatto", "why": "motivo breve"}],
 "tips": ["consigli utili per questo pasto, max 4"]}
REGOLE:
- La dieta e le allergie sono ASSOLUTE: non consigliare MAI un piatto che le viola, nemmeno come 'meno peggio'. Se un ingrediente nascosto e' dubbio (brodo di carne, gelatina, strutto, acciughe, salsa Worcestershire, formaggi con caglio animale per vegani), segnalalo in tweaks come domanda da fare al cameriere. Se nel menu non c'e' nulla di compatibile, lascia recommendations vuoto, nothing_good true, e in tips spiega cosa chiedere di adattare.
- Scegli in base a: calorie che gli restano per questo pasto (budget), proteine che gli mancano, cosa ha gia' mangiato oggi (bilancia: se ha fatto pasta a pranzo, stasera meglio proteine e verdure), ora del giorno e obiettivo di peso.
- NON INVENTARE MAI: consiglia SOLO piatti scritti nel menu, con il nome ESATTO e gli ingredienti che il menu dichiara. Non unire due piatti, non sostituire o aggiungere ingredienti (se il menu dice 'tagliatelle verdure' non e' 'tagliatelle ai funghi'). Ogni name delle raccomandazioni deve comparire identico in read_dishes. Se un ingrediente non e' scritto, non darlo per presente. Cambi possibili vanno solo in tweaks come richiesta al cameriere.
- Massimo 3 raccomandazioni, dalla migliore. Dai numeri concreti.
- nothing_good vale true solo se nessun piatto compatibile sta entro il budget con una porzione ragionevole. In quel caso compila comunque least_bad e usa eat_fraction e portion_advice per dire quanto lasciarne (es. 'solo pizza e poche calorie: mangiane meta' e lascia i bordi).
- Tono gentile, senza colpevolizzare e senza moralismi. Non consigliare MAI di saltare il pasto, di digiunare o porzioni da fame: un pasto completo resta sopra circa 350 kcal. Mangiare fuori ogni tanto va bene.
- Le stime di kcal sono approssimate (circa 25 per cento di errore): non fingere precisione.
- Se la foto non e' un menu o non si legge, unreadable true e liste vuote.
- Scrivi in italiano."""

    def _clean_dish(d):
        if not isinstance(d, dict):
            return None
        name = str(d.get('name') or '').strip()[:110]
        if not name:
            return None
        est = d.get('est') or {}
        frac = _num(d.get('eat_fraction'), 0.1, 1, 1)
        frac = min((1, 0.75, 0.5, 0.25), key=lambda x: abs(x - frac))
        fit = d.get('fit') if d.get('fit') in ('ottima', 'buona', 'accettabile') else 'accettabile'
        return {
            'name': name, 'translation': str(d.get('translation') or '').strip()[:110], 'fit': fit,
            'why': str(d.get('why') or '').strip()[:300],
            'est': {'kcal': round(_num(est.get('kcal'), 0, 3000)), 'protein': round(_num(est.get('protein'), 0, 200), 1),
                    'carbs': round(_num(est.get('carbs'), 0, 400), 1), 'fat': round(_num(est.get('fat'), 0, 200), 1)},
            'eat_fraction': frac, 'portion_advice': str(d.get('portion_advice') or '').strip()[:260],
            'tweaks': [str(t).strip()[:90] for t in (d.get('tweaks') or [])[:4] if str(t).strip()],
        }

    MEAT_RE = r"\b(carne|manzo|vitello|maiale|pollo|tacchino|agnello|prosciutto|salame|salsiccia|pancetta|speck|bresaola|wurstel|würstel|bacon|ragù|ragu|bolognese|carbonara|amatriciana|hamburger|cotoletta|bistecca|tagliata|fegato|trippa|coniglio|anatra|cinghiale|mortadella|guanciale|kebab|nduja|fleisch|poulet|schwein|rind)\b"
    FISH_RE = r"\b(pesce|tonno|salmone|orata|branzino|spigola|merluzzo|baccalà|acciughe|alici|sardine|gamberi|gamberoni|scampi|calamari|polpo|seppia|cozze|vongole|frutti di mare|aragosta|astice|sushi|sashimi|trota|pescespada|persico|fisch|poisson|lachs)\b"
    ANIMAL_RE = r"\b(formaggio|formaggi|mozzarella|parmigiano|grana|gorgonzola|burrata|ricotta|pecorino|taleggio|fontina|provola|scamorza|uova|uovo|frittata|panna|burro|latte|miele|gelato|tiramisu|tiramisù|yogurt|margherita|käse|ei|butter)\b"
    OK_RE = r"\b(vegan|vegana|vegano|vegetale|vegetali|senza (carne|pesce|formaggio|uova|latticini|burro))\b"

    def _diet_conflict(user, text):
        """Rete di sicurezza sui NOMI dei piatti: toglie cio' che viola dieta o esclusioni anche se il modello sbagliasse."""
        import re as _r
        t = (text or '').lower()
        diet = user.diet or 'omnivore'
        if diet != 'omnivore' and not _r.search(OK_RE, t):
            if _r.search(MEAT_RE, t):
                return "contiene carne: non compatibile con la tua dieta"
            if diet in ('vegetarian', 'vegan') and _r.search(FISH_RE, t):
                return "contiene pesce: non compatibile con la tua dieta"
            if diet == 'vegan' and _r.search(ANIMAL_RE, t):
                return "contiene latticini, uova o altri derivati animali: non compatibile con la dieta vegana"
        for ex in [x.strip().lower() for x in _r.split(r"[,;]", user.food_restrictions or '') if len(x.strip()) >= 3]:
            if _r.search(r"\b" + _r.escape(ex), t):
                return f"contiene {ex}, che hai escluso"
        return None

    @app.route('/api/food/menu/context', methods=['GET'])
    @token_required
    def food_menu_context(current_user):
        return jsonify(_menu_context(current_user))

    @app.route('/api/food/menu/analyze', methods=['POST'])
    @token_required
    def food_menu_analyze(current_user):
        """Legge la foto del menu e consiglia cosa ordinare. Le foto non vengono salvate."""
        if not openai_client:
            return jsonify({'error': 'OpenAI non configurato'}), 500
        import time
        now_t = time.time()
        calls = [t for t in _photo_calls.get(current_user.id, []) if now_t - t < 3600]
        if len(calls) >= 60:
            return jsonify({'error': "Troppe analisi in un'ora, riprova piu' tardi"}), 429
        data = request.get_json() or {}
        images = [i for i in (data.get('images') or []) if isinstance(i, str) and i.startswith('data:image/')][:3]
        if not images or sum(len(i) for i in images) > 14_000_000:
            return jsonify({'error': 'Foto non valide o troppo pesanti'}), 400
        note = (data.get('note') or '')[:300]
        ctx = _menu_context(current_user)

        ctx_text = (f"Dieta: {ctx['diet_label']}."
                    + (f" Allergie, intolleranze o cibi che NON mangia: {ctx['restrictions']}." if ctx['restrictions'] else '') + "\n"
                    + f"Ora: {ctx['time']}, e' il momento di: {ctx['meal']}.\n"
                    + f"Oggi ha gia' mangiato {ctx['eaten_kcal']} kcal e {ctx['eaten_protein']} g di proteine"
                    + (f": {', '.join(ctx['eaten_items'])}" if ctx['eaten_items'] else '') + ".\n"
                    + f"Obiettivo giornaliero: {ctx['goal_kcal']} kcal e {ctx['goal_protein']} g di proteine. "
                    + f"Gli restano {ctx['remaining_kcal']} kcal e {ctx['remaining_protein']} g di proteine.\n"
                    + f"BUDGET indicativo per questo pasto: circa {ctx['budget_kcal']} kcal.\n"
                    + (ctx['plan'] + "\n" if ctx['plan'] else '')
                    + (f"Richiesta dell'utente: {note}\n" if note else '')
                    + "Leggi il menu nelle foto e dimmi cosa ordinare.")
        content = [{"type": "text", "text": ctx_text}] + [{"type": "image_url", "image_url": {"url": im, "detail": "high"}} for im in images]

        try:
            resp = openai_client.chat.completions.create(
                model=MODEL_VISION,
                messages=[{"role": "system", "content": MENU_SYSTEM + _diet_rule(current_user)}, {"role": "user", "content": content}],
                response_format={"type": "json_object"}, max_tokens=2000, temperature=0.3)
            raw = resp.choices[0].message.content or '{}'
        except Exception as e:
            import traceback
            traceback.print_exc()
            return jsonify({'error': f'Errore analisi: {str(e)}'}), 500
        calls.append(now_t)
        _photo_calls[current_user.id] = calls

        try:
            parsed = json.loads(raw)
        except Exception:
            import re as _re
            m = _re.search(r'\{.*\}', raw, _re.S)
            try:
                parsed = json.loads(m.group(0)) if m else {}
            except Exception:
                parsed = {}
        recs = [x for x in (_clean_dish(d) for d in (parsed.get('recommendations') or [])[:3]) if x]
        # anti-invenzione: un piatto consigliato deve stare nella trascrizione del menu (tutte le parole del nome)
        import re as _rr
        _words = lambda s: set(w for w in _rr.findall(r"[a-zà-ù]{3,}", str(s).lower()) if w not in ('con', 'alla', 'alle', 'agli', 'dei', 'del', 'della', 'delle', 'the', 'and', 'with'))
        read_sets = [_words(x) for x in (parsed.get('read_dishes') or []) if x]
        if read_sets:
            def _in_menu(d):
                w = _words(d['name'])
                return not w or any(w <= rs for rs in read_sets)
            recs = [d for d in recs if _in_menu(d)]
            if parsed.get('least_bad') and isinstance(parsed['least_bad'], dict) and not _in_menu({'name': str(parsed['least_bad'].get('name') or '')}):
                parsed['least_bad'] = None
        least = _clean_dish(parsed.get('least_bad')) if parsed.get('least_bad') else None
        avoid_list = [{'name': str(a.get('name') or '')[:100], 'why': str(a.get('why') or '')[:200]} for a in (parsed.get('avoid') or [])[:3] if isinstance(a, dict) and a.get('name')]
        # controllo di sicurezza sui nomi: cio' che viola dieta o esclusioni finisce fra i piatti da evitare
        kept = []
        for d in recs:
            why = _diet_conflict(current_user, d['name'] + ' ' + d['translation'])
            if why:
                avoid_list.insert(0, {'name': d['name'], 'why': why.capitalize()})
            else:
                kept.append(d)
        recs = kept
        if least:
            why = _diet_conflict(current_user, least['name'] + ' ' + least['translation'])
            if why:
                avoid_list.insert(0, {'name': least['name'], 'why': why.capitalize()})
                least = None
        return jsonify({
            'context': ctx,
            'restaurant_type': str(parsed.get('restaurant_type') or '')[:80],
            'unreadable': bool(parsed.get('unreadable')) or (not recs and not least and not parsed.get('tips')),
            'recommendations': recs,
            'nothing_good': bool(parsed.get('nothing_good')) or (not recs and least is not None),
            'least_bad': least,
            'avoid': avoid_list[:4],
            'tips': [str(t)[:240] for t in (parsed.get('tips') or [])[:4] if str(t).strip()],
        })

    # ========== CONSIGLIO DELLO CHEF: ho fame, cosa mangio adesso ==========

    CHEF_SHARES = {'colazione': 0.20, 'pranzo': 0.35, 'merenda': 0.08, 'cena': 0.35}
    MEAL_IT = {'breakfast': 'colazione', 'lunch': 'pranzo', 'snack': 'merenda', 'dinner': 'cena'}

    def _chef_context(user):
        """Quanto ha mangiato, quanto resta, e quanto tenere da parte per i pasti che devono ancora arrivare."""
        base = _menu_context(user)
        now = _local_now()
        hf = now.hour + now.minute / 60
        if hf < 10.5:
            occ, after = 'colazione', ['pranzo', 'merenda', 'cena']
        elif hf < 12.5:
            occ, after = 'spuntino di meta\' mattina', ['pranzo', 'merenda', 'cena']
        elif hf < 14.5:
            occ, after = 'pranzo', ['merenda', 'cena']
        elif hf < 17.5:
            occ, after = 'merenda', ['cena']
        elif hf < 21:
            occ, after = 'cena', []
        else:
            occ, after = 'spuntino serale', []
        logged = {MEAL_IT.get(e.meal_type) for e in FoodEntry.query.filter_by(user_id=user.id, date=date.today()).all()}
        after = [m for m in after if m not in logged]
        goal = base['goal_kcal']
        reserve = round(sum(CHEF_SHARES[m] for m in after) * goal / 10) * 10
        budget = max(0, base['remaining_kcal'] - reserve)
        base.update({'occasion': occ, 'meals_after': after, 'reserve_kcal': reserve, 'budget_kcal': budget,
                     'mode': 'minimo' if budget < 120 else 'normale', 'hour_float': round(hf, 2)})
        return base

    CHEF_SYSTEM = """Sei uno chef nutrizionista pratico e simpatico. Ti dicono 'ho fame': guardi cosa ha gia' mangiato oggi, quante calorie gli restano e quali pasti devono ancora arrivare, e proponi 3 idee che lo SAZIANO. Rispondi SOLO con un oggetto JSON valido.
Formato:
{"hunger_read": "una frase su cosa vedi (calorie mangiate, cosa resta, cosa viene dopo)",
 "strategy": "come lo sazi in pratica (volume, proteine, fibre, temperatura, masticare...), in 1-2 frasi",
 "ideas": [{"name": "nome appetitoso", "time_min": minuti di preparazione,
    "ingredients": [{"item": "ingrediente", "qty": "quantita' in grammi o pezzi"}],
    "steps": ["passaggio breve", "max 4 passaggi"],
    "est": {"kcal": numero, "protein": g, "carbs": g, "fat": g},
    "why_it_fills": "perche' sazia con queste calorie, in una frase", "swap": "variante se manca un ingrediente o se vuole piu' dolce/salato"}],
 "if_still_hungry": "cosa fare se dopo 20 minuti ha ancora fame",
 "dinner_note": "se un pasto deve ancora arrivare: cosa tenere presente per quello (altrimenti vuoto)"}
REGOLE:
- La dieta e le allergie sono ASSOLUTE: non proporre MAI ingredienti che le violano.
- Rispetta il BUDGET indicato per questo momento: le idee devono stare dentro (al massimo un 15% sopra). Se e' una merenda e la cena deve ancora arrivare, tieni da parte le calorie per la cena: non mangiare quelle della cena adesso.
- Modalita' 'minimo' (poche calorie rimaste): proponi idee che saziano con pochissimo (circa 40-120 kcal): tanto volume e acqua (verdure, zuppe e brodi, insalate croccanti), proteine magre, fibre, cose calde o da masticare a lungo, bevande calde. Senza colpevolizzare e senza dire che deve mangiare di meno: dai trucchi concreti.
- Se invece il budget e' ampio, proponi qualcosa di piu' completo e piacevole, e rispetta la voglia indicata (salato, dolce, caldo, fresco, croccante).
- Se ha detto cosa ha in casa, usa quello. Altrimenti ingredienti comuni in Italia o Svizzera. Quantita' in grammi, tempi realistici rispetto al tempo che ha.
- Se la 'fame' e' piu' voglia che fame (nervosa, noia, stress), dillo con garbo in strategy e proponi anche un modo per distinguere o una pausa di 10 minuti, senza moralismi.
- Non consigliare mai di saltare pasti, digiunare o mangiare troppo poco: se e' sera tardi e ha mangiato davvero poco rispetto all'obiettivo, di' che e' giusto mangiare qualcosa di sostanzioso.
- Stime di calorie approssimate. Scrivi in italiano."""

    @app.route('/api/food/chef/context', methods=['GET'])
    @token_required
    def food_chef_context(current_user):
        return jsonify(_chef_context(current_user))

    @app.route('/api/food/chef', methods=['POST'])
    @token_required
    def food_chef(current_user):
        """Consiglio dello chef: idee per saziarti adesso, dentro il budget che ti resta."""
        if not openai_client:
            return jsonify({'error': 'OpenAI non configurato'}), 500
        import time
        now_t = time.time()
        calls = [t for t in _photo_calls.get(current_user.id, []) if now_t - t < 3600]
        if len(calls) >= 60:
            return jsonify({'error': "Troppe richieste in un'ora, riprova piu' tardi"}), 429
        data = request.get_json() or {}
        hunger = data.get('hunger') if data.get('hunger') in ('poca', 'tanta', 'lupo', 'voglia') else 'tanta'
        craving = data.get('craving') if data.get('craving') in ('salato', 'dolce', 'caldo', 'fresco', 'croccante', 'tutto') else 'tutto'
        place = data.get('place') if data.get('place') in ('casa', 'ufficio', 'fuori') else 'casa'
        time_min = int(_num(data.get('time_min'), 1, 120, 15))
        ingredients = (data.get('ingredients') or '')[:300]
        ctx = _chef_context(current_user)
        hunger_txt = {'poca': 'ha un po\' di fame', 'tanta': 'ha parecchia fame', 'lupo': 'ha una fame da lupi', 'voglia': 'dice che ha fame ma pare piu\' una voglia (nervosa, noia o stress)'}[hunger]
        text = (f"Dieta: {ctx['diet_label']}." + (f" Allergie o cibi che NON mangia: {ctx['restrictions']}." if ctx['restrictions'] else '') + "\n"
                f"Ora: {ctx['time']}, e' il momento di: {ctx['occasion']}.\n"
                f"Oggi ha gia' mangiato {ctx['eaten_kcal']} kcal e {ctx['eaten_protein']} g di proteine"
                + (f": {', '.join(ctx['eaten_items'])}" if ctx['eaten_items'] else '') + ".\n"
                f"Obiettivo giornaliero {ctx['goal_kcal']} kcal. Gli restano {ctx['remaining_kcal']} kcal.\n"
                + (f"Pasti che devono ancora arrivare oggi: {', '.join(ctx['meals_after'])}: tieni da parte circa {ctx['reserve_kcal']} kcal per quelli.\n" if ctx['meals_after'] else "Non ci sono altri pasti previsti oggi.\n")
                + f"BUDGET per questo momento: circa {ctx['budget_kcal']} kcal. Modalita': {ctx['mode']}.\n"
                + (ctx['plan'] + "\n" if ctx['plan'] else '')
                + f"Adesso {hunger_txt}. Gli va: {craving}. Si trova: {place}. Tempo a disposizione: {time_min} minuti.\n"
                + (f"In casa ha: {ingredients}.\n" if ingredients else '')
                + "Dammi 3 idee.")
        try:
            resp = openai_client.chat.completions.create(
                model=MODEL_CHAT,
                messages=[{"role": "system", "content": CHEF_SYSTEM + _diet_rule(current_user)}, {"role": "user", "content": text}],
                response_format={"type": "json_object"}, max_tokens=1800, temperature=0.6)
            raw = resp.choices[0].message.content or '{}'
        except Exception as e:
            import traceback
            traceback.print_exc()
            return jsonify({'error': f'Errore: {str(e)}'}), 500
        calls.append(now_t)
        _photo_calls[current_user.id] = calls
        try:
            parsed = json.loads(raw)
        except Exception:
            import re as _r3
            m = _r3.search(r'\{.*\}', raw, _r3.S)
            try:
                parsed = json.loads(m.group(0)) if m else {}
            except Exception:
                parsed = {}
        ideas, dropped = [], []
        for it in (parsed.get('ideas') or [])[:3]:
            if not isinstance(it, dict) or not str(it.get('name') or '').strip():
                continue
            ings = [{'item': str(g.get('item') or '')[:60], 'qty': str(g.get('qty') or '')[:30]} for g in (it.get('ingredients') or [])[:10] if isinstance(g, dict) and g.get('item')]
            est = it.get('est') or {}
            idea = {'name': str(it['name']).strip()[:90], 'time_min': int(_num(it.get('time_min'), 0, 180, 10)), 'ingredients': ings,
                    'steps': [str(x)[:160] for x in (it.get('steps') or [])[:4] if str(x).strip()],
                    'est': {'kcal': round(_num(est.get('kcal'), 0, 2500)), 'protein': round(_num(est.get('protein'), 0, 200), 1),
                            'carbs': round(_num(est.get('carbs'), 0, 400), 1), 'fat': round(_num(est.get('fat'), 0, 200), 1)},
                    'why_it_fills': str(it.get('why_it_fills') or '')[:220], 'swap': str(it.get('swap') or '')[:200]}
            idea['over_budget'] = bool(ctx['budget_kcal'] >= 0 and idea['est']['kcal'] > ctx['budget_kcal'] * 1.15 + 20)
            # rete di sicurezza: ingredienti che violano dieta o esclusioni
            why = _diet_conflict(current_user, idea['name'] + ' ' + ' '.join(g['item'] for g in ings))
            if why:
                dropped.append({'name': idea['name'], 'why': why})
            else:
                ideas.append(idea)
        return jsonify({
            'context': ctx, 'hunger_read': str(parsed.get('hunger_read') or '')[:260], 'strategy': str(parsed.get('strategy') or '')[:320],
            'ideas': ideas, 'dropped': dropped, 'if_still_hungry': str(parsed.get('if_still_hungry') or '')[:260],
            'dinner_note': str(parsed.get('dinner_note') or '')[:260],
        })

    @app.route('/api/food/photo/analyze', methods=['POST'])
    @token_required
    def food_photo_analyze(current_user):
        """Riconosce il piatto da una foto e stima grammi e valori nutrizionali.
        La foto NON viene salvata: va al modello e poi viene scartata."""
        if not openai_client:
            return jsonify({'error': 'OpenAI non configurato'}), 500

        import time
        now = time.time()
        calls = [t for t in _photo_calls.get(current_user.id, []) if now - t < 3600]
        if len(calls) >= 60:
            return jsonify({'error': "Troppe analisi in un'ora, riprova piu' tardi"}), 429

        data = request.get_json() or {}
        image = data.get('image') or ''
        if not image.startswith('data:image/') or len(image) > 8_000_000:
            return jsonify({'error': 'Immagine non valida o troppo grande'}), 400

        plate_cm = _num(data.get('plate_cm'), 10, 50, 26)
        fork_cm = data.get('fork_cm')
        fork_cm = _num(fork_cm, 10, 30, 0) if fork_cm else 0
        note = (data.get('note') or '')[:300]
        mode = 'package' if data.get('mode') == 'package' else 'plate'
        pieces = int(_num(data.get('pieces'), 1, 200, 1)) if mode == 'package' else None

        scale = f"Il piatto ha un diametro esterno di {plate_cm:.0f} cm."
        if fork_cm:
            scale += f" Accanto al piatto c'e' una forchetta lunga {fork_cm:.0f} cm: usala come secondo riferimento di scala."
        scale += " Usa questi riferimenti per stimare le dimensioni reali, lo spessore e quindi il peso di ogni alimento."

        system = """Sei un nutrizionista che stima i pasti da una foto. Rispondi SOLO con un oggetto JSON valido, senza testo fuori dal JSON.
Formato:
{"dish": "nome breve del piatto", "confidence": 0.0-1.0,
 "items": [{"name": "alimento in italiano", "grams": peso in grammi del cotto/servito come appare,
            "per100": {"kcal": ..., "protein": ..., "carbs": ..., "fat": ...},
            "confidence": 0.0-1.0, "note": "breve, facoltativa"}],
 "warnings": ["cose incerte: ingredienti nascosti, salse, olio, ecc."]}
Regole:
- Un elemento per alimento distinguibile (es. pasta, sugo, parmigiano, pane, insalata), non un elemento unico per tutto il piatto.
- Per ogni voce AMBIGUA aggiungi "variants": 2-4 alternative plausibili {"label": "nome breve", "name": "nome completo", "per100": {...}} che includano anche la versione che hai scelto. Esempi: bibita normale o zero, panino di manzo/pollo/vegetariano/pesce, latte intero o scremato, pasta bianca o integrale, caffe' amaro o zuccherato. Non aggiungere variants per voci non ambigue.
- Includi anche bevande (bicchieri, bottiglie, lattine: stima i ml e usali come grammi) e snack o dolci visibili (biscotti, barrette, frutta, gelato). Per le bevande i valori per100 sono per 100 ml.
- I valori per100 sono per 100 g di alimento COSI' COME SERVITO (cotto), secondo tabelle nutrizionali italiane/standard.
- Stima i grammi dalla scala fornita (diametro del piatto, forchetta) e dall'altezza/volume apparente del cibo.
- Se ci sono piu' piatti, ciotole o contenitori (es. pasta in un piatto e contorno di spinaci in un altro), il diametro indicato vale per il piatto principale (il piu' grande): stima gli altri contenitori per confronto con quello e con la forchetta, e crea una voce per ogni alimento.
- Se non sei sicuro, dillo in warnings e abbassa confidence; non inventare cio' che non si vede.
- Se nella foto non c'e' cibo, rispondi {"dish": "", "confidence": 0, "items": [], "warnings": ["Nessun cibo riconosciuto"]}."""

        PACKAGE_SYSTEM = """Sei un nutrizionista che riconosce prodotti confezionati da una foto (confezione, etichetta, bottiglia, lattina, anche vuote). Rispondi SOLO con un oggetto JSON valido.
Formato:
{"dish": "nome del prodotto con marca", "confidence": 0.0-1.0,
 "items": [{"name": "prodotto (marca)", "piece_grams": peso in grammi (o ml) di UN pezzo/porzione unitaria,
            "per100": {"kcal": ..., "protein": ..., "carbs": ..., "fat": ...},
            "confidence": 0.0-1.0, "note": "da dove vengono i valori"}],
 "warnings": ["cose incerte"]}
Regole:
- Se la tabella nutrizionale e' leggibile, usa ESATTAMENTE quei valori per 100 g/ml e il peso per pezzo o per porzione indicato.
- Per ogni voce AMBIGUA aggiungi "variants": 2-4 alternative plausibili {"label": "nome breve", "name": "nome completo", "per100": {...}} che includano anche la versione che hai scelto. Esempi: bibita normale o zero, panino di manzo/pollo/vegetariano/pesce, latte intero o scremato, pasta bianca o integrale, caffe' amaro o zuccherato. Non aggiungere variants per voci non ambigue.
- Se non e' leggibile, riconosci il prodotto (marca e tipo) e usa valori tipici della categoria, dicendolo in note e in warnings. Esempio: frollini con marmellata circa 420-450 kcal per 100 g.
- piece_grams e' il peso di un singolo pezzo (un biscotto, una barretta, una lattina). Se il prodotto e' una sola unita' (bottiglia, barretta), e' il peso intero.
- Non inventare marche che non si leggono. Se non capisci il prodotto, lascia items vuoto e scrivi un warning."""
        user_text = scale + (f"\nNota dell'utente: {note}" if note else "") + "\nAnalizza il piatto nella foto."
        if mode == 'package':
            system = PACKAGE_SYSTEM
            user_text = (f"L'utente ha consumato {pieces} pezzi/porzioni di questo prodotto."
                         + (f"\nNota dell'utente: {note}" if note else "")
                         + "\nIdentifica il prodotto dalla foto e dai i valori nutrizionali.")

        try:
            resp = openai_client.chat.completions.create(
                model=MODEL_VISION,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": [
                        {"type": "text", "text": user_text},
                        {"type": "image_url", "image_url": {"url": image, "detail": "high"}}
                    ]}
                ],
                response_format={"type": "json_object"},
                max_tokens=1500, temperature=0.2)
            raw = resp.choices[0].message.content or '{}'
        except Exception as e:
            import traceback
            traceback.print_exc()
            return jsonify({'error': f'Errore analisi: {str(e)}'}), 500

        calls.append(now)
        _photo_calls[current_user.id] = calls

        try:
            parsed = json.loads(raw)
        except Exception:
            import re as _re
            m = _re.search(r'\{.*\}', raw, _re.S)
            try:
                parsed = json.loads(m.group(0)) if m else {}
            except Exception:
                parsed = {}

        items = []
        for it in (parsed.get('items') or [])[:12]:
            if not isinstance(it, dict):
                continue
            name = str(it.get('name') or '').strip()[:80]
            if not name:
                continue
            p100 = it.get('per100') or {}
            protein = _num(p100.get('protein'), 0, 100)
            carbs = _num(p100.get('carbs'), 0, 100)
            fat = _num(p100.get('fat'), 0, 100)
            kcal = _num(p100.get('kcal'), 0, 900)
            macro_kcal = 4 * protein + 4 * carbs + 9 * fat
            # Coerenza: se le calorie dichiarate si discostano troppo dai macro, uso quelle dei macro
            if macro_kcal > 0 and (kcal == 0 or abs(kcal - macro_kcal) / macro_kcal > 0.35):
                kcal = macro_kcal
            variants = []
            for v in (it.get('variants') or [])[:5]:
                if not isinstance(v, dict):
                    continue
                vname = str(v.get('name') or v.get('label') or '').strip()[:80]
                vp = v.get('per100') or {}
                vpr, vc, vf = _num(vp.get('protein'), 0, 100), _num(vp.get('carbs'), 0, 100), _num(vp.get('fat'), 0, 100)
                vk = _num(vp.get('kcal'), 0, 900)
                vm = 4 * vpr + 4 * vc + 9 * vf
                if vm > 0 and (vk == 0 or abs(vk - vm) / vm > 0.35):
                    vk = vm
                if vname:
                    variants.append({'label': str(v.get('label') or vname)[:30], 'name': vname,
                                     'per100': {'kcal': round(vk, 1), 'protein': round(vpr, 1), 'carbs': round(vc, 1), 'fat': round(vf, 1)}})
            piece_g = _num(it.get('piece_grams'), 1, 1000, 0) if mode == 'package' else 0
            grams = round(piece_g * pieces) if piece_g else round(_num(it.get('grams'), 1, 1500, 100))
            items.append({
                'name': name,
                'grams': max(1, min(3000, grams)),
                'piece_g': round(piece_g, 1) if piece_g else None,
                'pieces': pieces if piece_g else None,
                'per100': {'kcal': round(kcal, 1), 'protein': round(protein, 1), 'carbs': round(carbs, 1), 'fat': round(fat, 1)},
                'confidence': round(_num(it.get('confidence'), 0, 1, 0.5), 2),
                'note': str(it.get('note') or '')[:160],
                'variants': variants if len(variants) > 1 else []
            })

        return jsonify({
            'dish': str(parsed.get('dish') or '')[:120],
            'confidence': round(_num(parsed.get('confidence'), 0, 1, 0.5), 2),
            'items': items,
            'warnings': [str(w)[:200] for w in (parsed.get('warnings') or [])[:5]],
            'scale': {'plate_cm': plate_cm, 'fork_cm': fork_cm or None}
        })

    @app.route('/api/food/batch', methods=['POST'])
    @token_required
    def add_food_batch(current_user):
        """Salva piu' voci di un pasto in una volta (usato dal wizard foto)."""
        data = request.get_json() or {}
        items = data.get('items') or []
        if not items or len(items) > 30:
            return jsonify({'error': 'Nessuna voce da salvare'}), 400
        meal_type = data.get('meal_type') if data.get('meal_type') in ('breakfast', 'lunch', 'dinner', 'snack') else 'snack'
        entry_date = date.today()
        if data.get('date'):
            try:
                entry_date = datetime.strptime(data['date'], '%Y-%m-%d').date()
            except Exception:
                pass
        saved = 0
        for it in items:
            name = str(it.get('food_name') or '').strip()[:255]
            kcal = int(round(_num(it.get('calories'), 0, 5000)))
            if not name or kcal <= 0:
                continue
            db.session.add(FoodEntry(
                user_id=current_user.id, date=entry_date, meal_type=meal_type, food_name=name,
                serving_size=_num(it.get('serving_size'), 0, 5000, 100), serving_unit='g',
                calories=kcal, protein=round(_num(it.get('protein'), 0, 500), 1),
                carbs=round(_num(it.get('carbs'), 0, 800), 1), fat=round(_num(it.get('fat'), 0, 500), 1),
                source='photo_ai'))
            saved += 1
        db.session.commit()
        return jsonify({'success': True, 'saved': saved})

    @app.route('/api/food/stats', methods=['GET'])
    @token_required
    def food_stats(current_user):
        """Calorie e macro per giorno / settimana / mese / anno, con barre per il grafico."""
        import calendar
        period = request.args.get('period', 'week')
        try:
            ref = datetime.strptime(request.args.get('date', ''), '%Y-%m-%d').date()
        except Exception:
            ref = date.today()

        if period == 'day':
            start = end = ref
        elif period == 'week':
            start = ref - timedelta(days=ref.weekday()); end = start + timedelta(days=6)
        elif period == 'month':
            start = ref.replace(day=1); end = ref.replace(day=calendar.monthrange(ref.year, ref.month)[1])
        elif period == 'year':
            start = date(ref.year, 1, 1); end = date(ref.year, 12, 31)
        else:
            return jsonify({'error': 'period non valido'}), 400

        entries = FoodEntry.query.filter(
            FoodEntry.user_id == current_user.id, FoodEntry.date >= start, FoodEntry.date <= end).all()
        metrics = DailyMetric.query.filter(
            DailyMetric.user_id == current_user.id, DailyMetric.date >= start, DailyMetric.date <= end).all()
        burned_by_date = {m.date: m.total_calories for m in metrics if m.total_calories}

        def zero():
            return {'kcal': 0, 'protein': 0.0, 'carbs': 0.0, 'fat': 0.0, 'dates': set()}

        def add(b, e):
            b['kcal'] += e.calories or 0; b['protein'] += e.protein or 0
            b['carbs'] += e.carbs or 0; b['fat'] += e.fat or 0; b['dates'].add(e.date)

        month_names = ['Gen', 'Feb', 'Mar', 'Apr', 'Mag', 'Giu', 'Lug', 'Ago', 'Set', 'Ott', 'Nov', 'Dic']
        day_names = ['Lun', 'Mar', 'Mer', 'Gio', 'Ven', 'Sab', 'Dom']
        meal_order = [('breakfast', 'Colazione'), ('lunch', 'Pranzo'), ('dinner', 'Cena'), ('snack', 'Snack')]

        buckets = []
        if period == 'day':
            for key, label in meal_order:
                b = zero()
                for e in entries:
                    if e.meal_type == key:
                        add(b, e)
                buckets.append((label, b, None))
        elif period in ('week', 'month'):
            d = start
            while d <= end:
                b = zero()
                for e in entries:
                    if e.date == d:
                        add(b, e)
                label = day_names[d.weekday()] if period == 'week' else str(d.day)
                buckets.append((label, b, burned_by_date.get(d)))
                d += timedelta(days=1)
        else:  # year
            for mth in range(1, 13):
                b = zero()
                bur = []
                for e in entries:
                    if e.date.month == mth:
                        add(b, e)
                for dd, v in burned_by_date.items():
                    if dd.month == mth:
                        bur.append(v)
                buckets.append((month_names[mth - 1], b, round(sum(bur) / len(bur)) if bur else None))

        out_buckets = []
        for label, b, burned in buckets:
            days = len(b['dates'])
            # in anno il grafico mostra la media per giorno tracciato, negli altri il totale
            value = round(b['kcal'] / days) if (period == 'year' and days) else b['kcal']
            out_buckets.append({
                'label': label, 'kcal': b['kcal'], 'value': value, 'days': days,
                'protein': round(b['protein'], 1), 'carbs': round(b['carbs'], 1), 'fat': round(b['fat'], 1),
                'burned': burned})

        total = zero()
        for e in entries:
            add(total, e)
        tracked = len(total['dates'])
        avg = (lambda v: round(v / tracked, 1)) if tracked else (lambda v: 0)
        p_k, c_k, f_k = total['protein'] * 4, total['carbs'] * 4, total['fat'] * 9
        macro_sum = p_k + c_k + f_k
        split = {'protein': round(p_k / macro_sum * 100), 'carbs': round(c_k / macro_sum * 100),
                 'fat': round(f_k / macro_sum * 100)} if macro_sum else {'protein': 0, 'carbs': 0, 'fat': 0}

        burned_vals = [v for d, v in burned_by_date.items() if d in total['dates']] if tracked else []
        burned_avg = round(sum(burned_vals) / len(burned_vals)) if burned_vals else None
        avg_kcal = round(total['kcal'] / tracked) if tracked else 0

        # energia: metabolismo basale + attivita' (dal Garmin: totale - attive); se manca il Garmin, basale stimato con la formula
        energy = None
        days_m = [m for m in metrics if m.total_calories and m.total_calories > 800]
        if days_m:
            tot_avg = round(sum(m.total_calories for m in days_m) / len(days_m))
            act_vals = [m.active_calories for m in days_m if m.active_calories is not None]
            act_avg = round(sum(act_vals) / len(act_vals)) if act_vals else None
            energy = {'source': 'garmin', 'days': len(days_m), 'total': tot_avg, 'active': act_avg,
                      'basal': (tot_avg - act_avg) if act_avg is not None else None}
        else:
            try:
                wrows = _weight_rows(current_user.id, 120)
                wv = _trend_values(wrows)[-1] if wrows else None
                bm = _bmr(current_user, wv) if wv else None
            except Exception:
                bm = None
            if bm:
                energy = {'source': 'formula', 'days': 0, 'total': None, 'active': None, 'basal': int(round(bm))}

        return jsonify({
            'energy': energy,
            'period': period, 'start': start.isoformat(), 'end': end.isoformat(),
            'buckets': out_buckets,
            'chart_unit': 'kcal/giorno (media)' if period == 'year' else 'kcal',
            'totals': {'kcal': total['kcal'], 'protein': round(total['protein'], 1),
                       'carbs': round(total['carbs'], 1), 'fat': round(total['fat'], 1)},
            'averages': {'kcal': avg_kcal, 'protein': avg(total['protein']), 'carbs': avg(total['carbs']), 'fat': avg(total['fat'])},
            'tracked_days': tracked,
            'macro_split': split,
            'burned_avg': burned_avg,
            'balance_avg': (burned_avg - avg_kcal) if (burned_avg and tracked) else None,
            'goals': {'calories': current_user.calorie_goal or 2000, 'protein': current_user.protein_goal or 120,
                      'carbs': current_user.carbs_goal or 250, 'fat': current_user.fat_goal or 70}
        })

    # ========== LOU - SCULPTING COACH ==========
    
    @app.route('/api/gym/exercises', methods=['GET'])
    @token_required
    def get_exercises_list(current_user):
        """Get available exercises for selection"""
        profile = GymProfile.query.filter_by(user_id=current_user.id).first()
        equipment = profile.get_equipment() if profile else ['barbell', 'dumbbells', 'cables', 'machines', 'bodyweight']
        
        exercises = get_exercises_for_ui(equipment)
        
        # Get user's current favorites and custom exercises
        favorites = profile.get_favorite_exercises() if profile else []
        custom = profile.get_custom_exercises() if profile and hasattr(profile, 'get_custom_exercises') else []
        
        return jsonify({
            'exercises': exercises,
            'favorites': favorites,
            'custom_exercises': custom
        })
    
    @app.route('/api/gym/profile', methods=['GET'])
    @token_required
    def get_gym_profile(current_user):
        """Get user's gym profile"""
        profile = GymProfile.query.filter_by(user_id=current_user.id).first()
        if not profile:
            return jsonify({
                'setup_complete': False,
                'profile': None
            })
        
        return jsonify({
            'setup_complete': profile.setup_complete,
            'profile': {
                'experience': profile.experience,
                'days_per_week': profile.days_per_week,
                'session_minutes': profile.session_minutes,
                'excluded_muscles': profile.get_excluded_muscles(),
                'priority_muscles': profile.get_priority_muscles(),
                'equipment': profile.get_equipment(),
                'intensity_modifier': profile.intensity_modifier,
                'primary_goal': profile.primary_goal,
                # Cycle tracking
                'track_cycle': getattr(profile, 'track_cycle', False),
                'cycle_length': getattr(profile, 'cycle_length', 28),
                'last_period_start': profile.last_period_start.isoformat() if getattr(profile, 'last_period_start', None) else None,
                # Periodization
                'periodization_type': getattr(profile, 'periodization_type', 'simple'),
                # Favorite exercises
                'favorite_exercises': profile.get_favorite_exercises() if hasattr(profile, 'get_favorite_exercises') else [],
                # Custom exercises
                'custom_exercises': profile.get_custom_exercises() if hasattr(profile, 'get_custom_exercises') else []
            }
        })
    
    @app.route('/api/gym/profile', methods=['POST'])
    @token_required
    def save_gym_profile(current_user):
        """Save or update gym profile"""
        data = request.get_json()
        
        profile = GymProfile.query.filter_by(user_id=current_user.id).first()
        if not profile:
            profile = GymProfile(user_id=current_user.id)
            db.session.add(profile)
        
        if 'experience' in data:
            profile.experience = data['experience']
        if 'days_per_week' in data:
            profile.days_per_week = data['days_per_week']
        if 'session_minutes' in data:
            profile.session_minutes = data['session_minutes']
        if 'excluded_muscles' in data:
            profile.set_excluded_muscles(data['excluded_muscles'])
        if 'priority_muscles' in data:
            profile.set_priority_muscles(data['priority_muscles'])
        if 'equipment' in data:
            profile.equipment = json.dumps(data['equipment'])
        if 'intensity_modifier' in data:
            profile.intensity_modifier = data['intensity_modifier']
        if 'primary_goal' in data:
            profile.primary_goal = data['primary_goal']
        if 'setup_complete' in data:
            profile.setup_complete = data['setup_complete']
        
        # Cycle tracking (Dr. Stacy Sims)
        if 'track_cycle' in data:
            profile.track_cycle = data['track_cycle']
        if 'cycle_length' in data:
            profile.cycle_length = data['cycle_length']
        if 'last_period_start' in data and data['last_period_start']:
            from datetime import datetime
            profile.last_period_start = datetime.strptime(data['last_period_start'], '%Y-%m-%d').date()
        
        # Periodization type
        if 'periodization_type' in data:
            profile.periodization_type = data['periodization_type']
        
        # Favorite exercises
        if 'favorite_exercises' in data:
            profile.set_favorite_exercises(data['favorite_exercises'])
        
        # Custom exercises
        if 'custom_exercises' in data:
            profile.set_custom_exercises(data['custom_exercises'])
        
        db.session.commit()
        return jsonify({'success': True, 'message': 'Profilo salvato'})
    
    @app.route('/api/gym/reset', methods=['POST'])
    @token_required
    def reset_gym_data(current_user):
        """Reset all gym data for user - start fresh"""
        import json
        try:
            # Delete exercise logs
            ExerciseLog.query.filter_by(user_id=current_user.id).delete()
            
            # Delete workout sessions
            WorkoutSession.query.filter_by(user_id=current_user.id).delete()
            
            # Delete program exercises (through workout days)
            programs = WorkoutProgram.query.filter_by(user_id=current_user.id).all()
            for program in programs:
                days = WorkoutDay.query.filter_by(program_id=program.id).all()
                for day in days:
                    ProgramExercise.query.filter_by(workout_day_id=day.id).delete()
                WorkoutDay.query.filter_by(program_id=program.id).delete()
            
            # Delete programs
            WorkoutProgram.query.filter_by(user_id=current_user.id).delete()
            
            # Reset profile (keep user but clear settings)
            profile = GymProfile.query.filter_by(user_id=current_user.id).first()
            if profile:
                profile.setup_complete = False
                profile.experience = 'beginner'
                profile.days_per_week = 3
                profile.session_minutes = 60
                profile.excluded_muscles = json.dumps([])
                profile.priority_muscles = json.dumps(['glutes', 'legs'])
                profile.equipment = json.dumps(['barbell', 'dumbbells', 'cables', 'machines'])
                profile.primary_goal = 'toning'
                profile.periodization_type = 'simple'
                profile.favorite_exercises = json.dumps([])
                profile.custom_exercises = json.dumps([])
            
            db.session.commit()
            return jsonify({'success': True, 'message': '🔄 Tutti i dati resettati! Ricomincia da zero.'})
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': str(e)}), 500
    
    @app.route('/api/gym/generate-program', methods=['POST'])
    @token_required
    def generate_gym_program(current_user):
        """Generate workout program using exercise database"""
        profile = GymProfile.query.filter_by(user_id=current_user.id).first()
        if not profile:
            return jsonify({'error': 'Prima configura il profilo'}), 400
        
        try:
            # Get user settings
            days_per_week = profile.days_per_week
            priority_muscles = profile.get_priority_muscles()
            excluded_muscles = profile.get_excluded_muscles()
            equipment = profile.get_equipment()
            experience = profile.experience
            periodization = getattr(profile, 'periodization_type', 'simple') or 'simple'
            favorite_exercises = profile.get_favorite_exercises() if hasattr(profile, 'get_favorite_exercises') else []
            custom_exercises = profile.get_custom_exercises() if hasattr(profile, 'get_custom_exercises') else []
            
            # Get exercise history for weight suggestions
            exercise_history = {}
            recent_exercises = db.session.query(
                ExerciseLog.exercise_name,
                db.func.max(ExerciseLog.weight_kg).label('max_weight'),
                db.func.avg(ExerciseLog.weight_kg).label('avg_weight')
            ).filter_by(user_id=current_user.id).group_by(ExerciseLog.exercise_name).all()
            
            for ex in recent_exercises:
                exercise_history[ex.exercise_name.lower()] = {
                    'max': float(ex.max_weight) if ex.max_weight else 0,
                    'avg': float(ex.avg_weight) if ex.avg_weight else 0
                }
            
            # Define split based on days per week
            if days_per_week <= 2:
                split_type = "Full Body"
                day_configs = [
                    {'name': 'Full Body A', 'muscles': ['glutes', 'quads', 'back', 'shoulders'], 'day': 1},
                    {'name': 'Full Body B', 'muscles': ['glutes', 'hamstrings', 'chest', 'arms'], 'day': 4},
                ][:days_per_week]
            elif days_per_week == 3:
                split_type = "Push Pull Legs"
                day_configs = [
                    {'name': 'Lower A - Glute Focus', 'muscles': ['glutes', 'quads', 'hamstrings'], 'day': 1},
                    {'name': 'Upper', 'muscles': ['back', 'chest', 'shoulders', 'arms'], 'day': 3},
                    {'name': 'Lower B - Quad Focus', 'muscles': ['quads', 'glutes', 'hamstrings', 'abs'], 'day': 5},
                ]
            elif days_per_week == 4:
                split_type = "Upper Lower"
                day_configs = [
                    {'name': 'Lower A - Glute Focus', 'muscles': ['glutes', 'quads'], 'day': 1},
                    {'name': 'Upper A - Push', 'muscles': ['chest', 'shoulders', 'arms'], 'day': 2},
                    {'name': 'Lower B - Posterior', 'muscles': ['hamstrings', 'glutes', 'abs'], 'day': 4},
                    {'name': 'Upper B - Pull', 'muscles': ['back', 'shoulders', 'arms'], 'day': 5},
                ]
            else:  # 5-6 days
                split_type = "PPL x2"
                day_configs = [
                    {'name': 'Push', 'muscles': ['chest', 'shoulders', 'arms'], 'day': 1},
                    {'name': 'Pull', 'muscles': ['back', 'arms'], 'day': 2},
                    {'name': 'Legs & Glutes', 'muscles': ['glutes', 'quads', 'hamstrings'], 'day': 3},
                    {'name': 'Upper Mix', 'muscles': ['shoulders', 'chest', 'back'], 'day': 4},
                    {'name': 'Glute Focus', 'muscles': ['glutes', 'hamstrings', 'abs'], 'day': 5},
                    {'name': 'Full Body', 'muscles': ['quads', 'back', 'arms'], 'day': 6},
                ][:days_per_week]
            
            # Adjust for priority muscles - always include them
            for config in day_configs:
                for pm in priority_muscles:
                    if pm == 'legs':
                        if 'glutes' not in config['muscles'] and 'quads' not in config['muscles']:
                            config['muscles'].insert(0, 'glutes')
                    elif pm not in config['muscles'] and pm not in excluded_muscles:
                        config['muscles'].insert(0, pm)
            
            # Remove excluded muscles
            for config in day_configs:
                config['muscles'] = [m for m in config['muscles'] if m not in excluded_muscles]
            
            # DUP day types
            dup_day_types = ['strength', 'hypertrophy', 'metabolic']
            
            # Build program data
            program_days = []
            
            for i, config in enumerate(day_configs):
                # Determine day type for DUP
                if periodization == 'dup':
                    day_type = dup_day_types[i % 3]
                else:
                    day_type = 'hypertrophy'  # default
                
                # Select exercises for this day
                day_exercises = []
                exercises_per_muscle = max(1, 4 // len(config['muscles'])) if config['muscles'] else 2
                
                for muscle in config['muscles']:
                    # Get exercises from database
                    available = get_exercises_for_muscle(muscle, equipment)
                    
                    # Add custom exercises for this muscle to available list
                    custom_for_muscle = [ex for ex in custom_exercises if ex.get('muscle') == muscle]
                    for custom in custom_for_muscle:
                        available.append({
                            'id': custom['id'],
                            'name': custom['name'],
                            'primary': muscle,
                            'equipment': equipment[0] if equipment else 'bodyweight'
                        })
                    
                    if not available:
                        continue
                    
                    # Priority: favorites first, then tier1, then others
                    selected = []
                    
                    # Add ALL favorite exercises for this muscle first (no limit)
                    for ex in available:
                        if ex['id'] in favorite_exercises and len(selected) < exercises_per_muscle:
                            selected.append(ex)
                    
                    # Fill with tier1 if needed
                    tier1 = [ex for ex in available if get_exercise_by_id(ex['id']) is not None]
                    for ex in tier1:
                        if len(selected) >= exercises_per_muscle:
                            break
                        if ex['id'] not in [s['id'] for s in selected]:
                            selected.append(ex)
                    
                    # Fill with any remaining
                    for ex in available:
                        if len(selected) >= exercises_per_muscle:
                            break
                        if ex['id'] not in [s['id'] for s in selected]:
                            selected.append(ex)
                    
                    # Add to day exercises with rep scheme based on day_type
                    for ex in selected:
                        rep_config = {
                            'strength': {'sets': 4, 'reps_min': 4, 'reps_max': 6, 'rpe': 8, 'rest': 180},
                            'hypertrophy': {'sets': 3, 'reps_min': 8, 'reps_max': 12, 'rpe': 7, 'rest': 90},
                            'metabolic': {'sets': 3, 'reps_min': 15, 'reps_max': 20, 'rpe': 7, 'rest': 45}
                        }.get(day_type, {'sets': 3, 'reps_min': 8, 'reps_max': 12, 'rpe': 7, 'rest': 90})
                        
                        # Calculate suggested weight from history
                        ex_name_lower = ex['name'].lower()
                        suggested_weight = 20  # default
                        if ex_name_lower in exercise_history:
                            hist = exercise_history[ex_name_lower]
                            suggested_weight = round(hist['avg'] * 0.9, 1)  # 90% of average
                        elif experience == 'beginner':
                            suggested_weight = 15
                        elif experience == 'intermediate':
                            suggested_weight = 25
                        else:
                            suggested_weight = 35
                        
                        day_exercises.append({
                            'name': ex['name'],
                            'muscle_group': muscle,
                            'equipment': ex.get('equipment', ['bodyweight'])[0] if isinstance(ex.get('equipment'), list) else ex.get('equipment', 'bodyweight'),
                            'sets': rep_config['sets'],
                            'reps_min': rep_config['reps_min'],
                            'reps_max': rep_config['reps_max'],
                            'rest_seconds': rep_config['rest'],
                            'rpe_target': rep_config['rpe'],
                            'suggested_weight': suggested_weight,
                            'notes': ''
                        })
                
                # Limit to reasonable number and order (compounds first)
                day_exercises = day_exercises[:6]
                
                day_name = config['name']
                if periodization == 'dup':
                    type_emoji = {'strength': '🔴', 'hypertrophy': '💪', 'metabolic': '🔥'}.get(day_type, '')
                    day_name = f"{config['name']} {type_emoji}"
                
                program_days.append({
                    'day_of_week': config['day'],
                    'name': day_name,
                    'muscle_groups': config['muscles'],
                    'day_type': day_type,
                    'exercises': day_exercises
                })
            
            # Deactivate old programs
            WorkoutProgram.query.filter_by(user_id=current_user.id, is_active=True).update({'is_active': False})
            
            # Create program name
            focus = ', '.join(priority_muscles[:2]) if priority_muscles else 'Full Body'
            program_name = f"Lou {split_type} - {focus.title()}"
            
            # Create new program
            program = WorkoutProgram(
                user_id=current_user.id,
                name=program_name,
                split_type=split_type,
                weeks_total=6,
                current_week=1,
                is_active=True,
                created_by_ai=True,
                started_at=datetime.utcnow()
            )
            db.session.add(program)
            db.session.flush()


            # Create workout days from database-generated program
            for i, day_data in enumerate(program_days):
                day = WorkoutDay(
                    program_id=program.id,
                    day_of_week=day_data.get('day_of_week', i + 1),
                    name=day_data.get('name', f'Giorno {i+1}'),
                    muscle_groups=json.dumps(day_data.get('muscle_groups', [])),
                    estimated_minutes=profile.session_minutes,
                    order=i
                )
                db.session.add(day)
                db.session.flush()
                
                # Create exercises
                for j, ex_data in enumerate(day_data.get('exercises', [])):
                    exercise = ProgramExercise(
                        workout_day_id=day.id,
                        order=j,
                        name=ex_data.get('name', 'Esercizio'),
                        muscle_group=ex_data.get('muscle_group'),
                        equipment=ex_data.get('equipment'),
                        sets=ex_data.get('sets', 4),
                        reps_min=ex_data.get('reps_min', 8),
                        reps_max=ex_data.get('reps_max', 12),
                        rest_seconds=ex_data.get('rest_seconds', 90),
                        rpe_target=ex_data.get('rpe_target', 7),
                        suggested_weight=ex_data.get('suggested_weight'),
                        notes=ex_data.get('notes', '')
                    )
                    db.session.add(exercise)
            
            db.session.commit()
            
            return jsonify({
                'success': True,
                'program_id': program.id,
                'message': f'Programma "{program.name}" creato con {len(program_days)} giorni!'
            })
            
        except Exception as e:
            db.session.rollback()
            import traceback
            traceback.print_exc()
            return jsonify({'error': str(e)}), 500
    
    @app.route('/api/gym/program', methods=['GET'])
    @token_required
    def get_gym_program(current_user):
        """Get active workout program"""
        program = WorkoutProgram.query.filter_by(
            user_id=current_user.id, 
            is_active=True
        ).first()
        
        if not program:
            return jsonify({'program': None})
        
        days = []
        for day in program.days.order_by(WorkoutDay.order):
            exercises = []
            for ex in day.exercises.order_by(ProgramExercise.order):
                # Get last logged weight for this exercise
                last_log = ExerciseLog.query.filter_by(
                    user_id=current_user.id,
                    exercise_name=ex.name
                ).order_by(ExerciseLog.date.desc()).first()
                
                exercises.append({
                    'id': ex.id,
                    'name': ex.name,
                    'muscle_group': ex.muscle_group,
                    'equipment': ex.equipment,
                    'sets': ex.sets,
                    'reps_min': ex.reps_min,
                    'reps_max': ex.reps_max,
                    'rest_seconds': ex.rest_seconds,
                    'rpe_target': ex.rpe_target,
                    'notes': ex.notes,
                    'suggested_weight': ex.suggested_weight,
                    'last_weight': last_log.weight_kg if last_log else None,
                    'last_reps': last_log.get_reps_array() if last_log else None
                })
            
            days.append({
                'id': day.id,
                'day_of_week': day.day_of_week,
                'name': day.name,
                'muscle_groups': day.get_muscle_groups(),
                'estimated_minutes': day.estimated_minutes,
                'exercises': exercises
            })
        
        return jsonify({
            'program': {
                'id': program.id,
                'name': program.name,
                'split_type': program.split_type,
                'weeks_total': program.weeks_total,
                'current_week': program.current_week,
                'started_at': program.started_at.isoformat() if program.started_at else None,
                'days': days
            }
        })
    
    @app.route('/api/gym/today', methods=['GET'])
    @token_required
    def get_today_workout(current_user):
        """Get today's scheduled workout with smart weight suggestions"""
        try:
            program = WorkoutProgram.query.filter_by(
                user_id=current_user.id, 
                is_active=True
            ).first()
            
            if not program:
                return jsonify({'workout': None, 'message': 'Nessun programma attivo'})
            
            # Calculate current week based on started_at
            if program.started_at:
                started_date = program.started_at.date() if hasattr(program.started_at, 'date') else program.started_at
                days_elapsed = (date.today() - started_date).days
                calculated_week = (days_elapsed // 7) + 1
                
                # Update current_week if changed
                if calculated_week != program.current_week:
                    program.current_week = calculated_week
                    db.session.commit()
                
                # Check if program completed
                if calculated_week > program.weeks_total:
                    return jsonify({
                        'workout': None,
                        'message': f'🎉 Programma completato! {program.weeks_total} settimane finite!',
                        'program_completed': True,
                        'weeks_completed': program.weeks_total,
                        'suggestion': 'Genera un nuovo ciclo per continuare a progredire!'
                    })
            
            # Get today's day of week (1=Monday, 7=Sunday)
            today_dow = date.today().isoweekday()
            
            # Find matching workout day
            workout_day = WorkoutDay.query.filter_by(
                program_id=program.id,
                day_of_week=today_dow
            ).first()
            
            if not workout_day:
                return jsonify({
                    'workout': None, 
                    'message': 'Oggi è giorno di riposo 🧘',
                    'next_workout': _get_next_workout_day(program)
                })
            
            # Check if already completed today
            today_session = WorkoutSession.query.filter_by(
                user_id=current_user.id,
                date=date.today()
            ).first()
            
            # Get profile for periodization
            profile = GymProfile.query.filter_by(user_id=current_user.id).first()
            periodization = getattr(profile, 'periodization_type', 'simple') if profile else 'simple'
            
            # Calculate periodization phase and weight modifier
            phase_info = None
            weight_modifier = 1.0  # 1.0 = no change
            
            if periodization == 'weekly' and program.current_week:
                week = program.current_week
                if week <= 2:
                    phase_info = {'phase': 'accumulo', 'label': '🟢 Accumulo', 'description': 'Volume alto, costruisci la base'}
                    weight_modifier = 1.0  # peso normale
                elif week <= 4:
                    phase_info = {'phase': 'intensificazione', 'label': '🟡 Intensificazione', 'description': 'Aumenta i carichi!'}
                    weight_modifier = 1.05  # +5%
                elif week == 5:
                    phase_info = {'phase': 'peak', 'label': '🔴 Peak', 'description': 'Settimana di massimali!'}
                    weight_modifier = 1.10  # +10%
                else:  # week 6+
                    phase_info = {'phase': 'deload', 'label': '⚪ Deload', 'description': 'Recupero attivo, -40% peso'}
                    weight_modifier = 0.60  # -40%
            
            elif periodization == 'dup':
                # DUP: detect day type from workout name
                day_name = workout_day.name.lower() if workout_day else ''
                if '🔴' in workout_day.name or 'forza' in day_name or 'strength' in day_name:
                    current_day_type = 'strength'
                    phase_info = DUP_CONFIG['strength'].copy()
                    phase_info['phase'] = 'strength'
                elif '🔥' in workout_day.name or 'volume' in day_name or 'metabolic' in day_name:
                    current_day_type = 'volume'
                    phase_info = DUP_CONFIG['volume'].copy()
                    phase_info['phase'] = 'volume'
                else:
                    current_day_type = 'hypertrophy'
                    phase_info = DUP_CONFIG['hypertrophy'].copy()
                    phase_info['phase'] = 'hypertrophy'
            else:
                current_day_type = 'hypertrophy'
            
            exercises = []
            for ex in workout_day.exercises.order_by(ProgramExercise.order):
                try:
                    last_log = ExerciseLog.query.filter_by(
                        user_id=current_user.id,
                        exercise_name=ex.name
                    ).order_by(ExerciseLog.date.desc()).first()
                    
                    # Today's log if exists
                    today_log = ExerciseLog.query.filter_by(
                        user_id=current_user.id,
                        exercise_id=ex.id,
                        date=date.today()
                    ).first()
                    
                    # Determine target reps based on day type
                    if periodization == 'dup' and phase_info:
                        target_reps = phase_info.get('reps_min', ex.reps_min)
                        target_sets = phase_info.get('sets_default', ex.sets)
                        target_rpe = phase_info.get('rpe_target', 7)
                        reps_max = phase_info.get('reps_max', ex.reps_max)
                    else:
                        target_reps = ex.reps_min
                        target_sets = ex.sets
                        target_rpe = ex.rpe_target or 7
                        reps_max = ex.reps_max
                    
                    # Use new DUP smart weight function
                    smart_weight, smart_reason, progress_info = _get_smart_weight_dup(
                        current_user.id, ex.name, current_day_type, target_sets, target_reps
                    )
                    
                    # Override target_reps with suggested_reps from progress if available
                    if progress_info and progress_info.get('suggested_reps'):
                        target_reps = progress_info['suggested_reps']
                    
                    # If no history, use defaults
                    if smart_weight is None:
                        if ex.suggested_weight and ex.suggested_weight > 0:
                            smart_weight = ex.suggested_weight
                        else:
                            ex_lower = ex.name.lower()
                            if any(x in ex_lower for x in ['squat', 'deadlift', 'hip thrust', 'leg press']):
                                smart_weight = 40
                            elif any(x in ex_lower for x in ['row', 'press', 'pulldown']):
                                smart_weight = 30
                            elif any(x in ex_lower for x in ['curl', 'extension', 'raise', 'fly', 'kickback']):
                                smart_weight = 8
                            else:
                                smart_weight = 20
                    
                    # Get progression analysis for this exercise
                    progression = _analyze_exercise_progression(current_user.id, ex.name)
                    
                    # Get range from DUP config
                    range_min = phase_info.get('reps_min', 3) if periodization == 'dup' and phase_info else ex.reps_min
                    range_max = phase_info.get('reps_max', 5) if periodization == 'dup' and phase_info else ex.reps_max
                    
                    exercises.append({
                        'id': ex.id,
                        'name': ex.name,
                        'muscle_group': ex.muscle_group,
                        'equipment': ex.equipment,
                        'sets': target_sets,
                        # Range del giorno (es. 3-5 per forza)
                        'reps_min': range_min,
                        'reps_max': range_max,
                        # Target personale corrente (es. 4)
                        'target_reps': target_reps,
                        'rest_seconds': phase_info.get('rest_seconds', ex.rest_seconds) if periodization == 'dup' and phase_info else ex.rest_seconds,
                        'rpe_target': target_rpe,
                        'notes': ex.notes,
                        'last_weight': last_log.weight_kg if last_log else None,
                        'last_reps': last_log.get_reps_array() if last_log else None,
                        'completed': today_log is not None,
                        'today_log': {
                            'weight': today_log.weight_kg,
                            'reps': today_log.get_reps_array(),
                            'rpe': today_log.rpe,
                            'feedback': today_log.feedback
                        } if today_log else None,
                        # SMART DUP DATA
                        'smart_weight': smart_weight,
                        'smart_reason': smart_reason,
                        'progress_info': progress_info,
                        'day_type': current_day_type,
                        'trend': progression['trend'] if progression else None,
                        'weight_change': progression['weight_change'] if progression else None,
                        'sessions_logged': progression['sessions'] if progression else 0
                    })
                except Exception as ex_error:
                    print(f"[ERROR] Exercise {ex.name}: {ex_error}")
                    exercises.append({
                        'id': ex.id,
                        'name': ex.name,
                        'muscle_group': ex.muscle_group,
                        'equipment': ex.equipment,
                        'sets': ex.sets,
                        'reps_min': ex.reps_min,
                        'reps_max': ex.reps_max,
                        'rest_seconds': ex.rest_seconds,
                        'rpe_target': ex.rpe_target,
                        'notes': ex.notes,
                        'last_weight': None,
                        'completed': False,
                        'today_log': None,
                        'smart_weight': ex.suggested_weight,
                        'smart_reason': None,
                        'trend': None,
                        'weight_change': None,
                        'sessions_logged': 0
                    })
            
            # Get Lou's motivation based on recovery
            motivation = _get_lou_motivation(current_user)
            
            # Check if deload needed
            progression_context = _build_lou_progression_context(current_user.id)
            needs_deload = progression_context.get('needs_deload', False) if progression_context else False
            avg_rpe = progression_context.get('avg_rpe_week', 7) if progression_context else 7
            
            # Get cycle phase if tracking (profile already loaded above)
            cycle_phase = None
            try:
                if profile and hasattr(profile, 'track_cycle') and profile.track_cycle:
                    cycle_phase = profile.get_cycle_phase()
            except Exception:
                pass  # Columns don't exist yet
            
            return jsonify({
                'workout': {
                    'day_id': workout_day.id,
                    'name': workout_day.name,
                    'muscle_groups': workout_day.get_muscle_groups(),
                    'estimated_minutes': workout_day.estimated_minutes,
                    'exercises': exercises,
                    'completed': today_session is not None
                },
                'week': program.current_week,
                'weeks_total': program.weeks_total,
                'motivation': motivation,
                'needs_deload': needs_deload,
                'avg_rpe_week': avg_rpe,
                'cycle_phase': cycle_phase,
                'periodization': periodization,
                'phase_info': phase_info
            })
        except Exception as e:
            import traceback
            print(f"[ERROR] get_today_workout: {e}")
            traceback.print_exc()
            return jsonify({'error': str(e)}), 500
    
    def _get_next_workout_day(program):
        """Find next scheduled workout day"""
        today_dow = date.today().isoweekday()
        days = WorkoutDay.query.filter_by(program_id=program.id).order_by(WorkoutDay.day_of_week).all()
        
        for day in days:
            if day.day_of_week > today_dow:
                return {'name': day.name, 'day_of_week': day.day_of_week}
        
        # Wrap to next week
        if days:
            return {'name': days[0].name, 'day_of_week': days[0].day_of_week}
        return None
    
    def _get_lou_motivation(user):
        """Generate Lou's motivation message based on context"""
        # Get recovery data
        yesterday = date.today() - timedelta(days=1)
        metric = DailyMetric.query.filter_by(user_id=user.id, date=yesterday).first()
        
        # Get last workout
        last_session = WorkoutSession.query.filter_by(user_id=user.id).order_by(WorkoutSession.date.desc()).first()
        days_since = (date.today() - last_session.date).days if last_session else 999
        
        recovery = metric.recovery_score if metric else None
        sleep = metric.sleep_seconds / 3600 if metric and metric.sleep_seconds else None
        
        if days_since >= 3:
            return "Ehi bella! Mi sei mancata 💪 Torniamo a spaccare?"
        elif recovery and recovery >= 70:
            return f"Recovery al {recovery}%! Sei carica, oggi si spinge! 🔥"
        elif recovery and recovery < 50:
            return "Vedo che sei un po' scarica... Focus tecnica oggi, niente PR 💜"
        elif sleep and sleep < 6:
            return f"Solo {sleep:.1f}h di sonno? Ascolta il corpo, oggi andiamo soft 🌙"
        else:
            return "Pronta a scolpire quel fisico? Let's go! 🍑"
    
    @app.route('/api/gym/reschedule', methods=['POST'])
    @token_required
    def reschedule_workout(current_user):
        """Reschedule a workout to a different day"""
        data = request.get_json()
        
        workout_day_id = data.get('workout_day_id')
        new_day = data.get('new_day')  # 1-7 (Mon-Sun)
        
        if not workout_day_id or not new_day:
            return jsonify({'error': 'Missing workout_day_id or new_day'}), 400
        
        if new_day < 1 or new_day > 7:
            return jsonify({'error': 'new_day must be 1-7'}), 400
        
        workout_day = WorkoutDay.query.get(workout_day_id)
        if not workout_day:
            return jsonify({'error': 'Workout day not found'}), 404
        
        # Check user owns this program
        program = WorkoutProgram.query.get(workout_day.program_id)
        if not program or program.user_id != current_user.id:
            return jsonify({'error': 'Not authorized'}), 403
        
        # Check if new_day already has a workout
        existing = WorkoutDay.query.filter_by(
            program_id=program.id,
            day_of_week=new_day
        ).first()
        
        if existing and existing.id != workout_day_id:
            # Swap the days
            old_day = workout_day.day_of_week
            existing.day_of_week = old_day
        
        workout_day.day_of_week = new_day
        db.session.commit()
        
        day_names = ['', 'Lunedì', 'Martedì', 'Mercoledì', 'Giovedì', 'Venerdì', 'Sabato', 'Domenica']
        return jsonify({
            'success': True,
            'message': f'Allenamento spostato a {day_names[new_day]}!'
        })
    
    @app.route('/api/gym/log', methods=['POST'])
    @token_required
    def log_exercise(current_user):
        """Log a completed exercise with DUP tracking"""
        data = request.get_json()
        
        exercise_id = data.get('exercise_id')
        exercise_name = data.get('exercise_name')
        weight = data.get('weight')
        reps = data.get('reps', [])  # array of reps per set
        rpe = data.get('rpe')
        feedback = data.get('feedback')  # too_easy, perfect, too_hard
        
        # DUP tracking data
        day_type = data.get('day_type')  # strength, hypertrophy, volume
        target_reps = data.get('target_reps')
        target_rpe = data.get('target_rpe')
        
        if not exercise_name:
            return jsonify({'error': 'Nome esercizio richiesto'}), 400
        
        # Check for PR
        is_pr = False
        last_best = ExerciseLog.query.filter_by(
            user_id=current_user.id,
            exercise_name=exercise_name
        ).order_by(ExerciseLog.weight_kg.desc()).first()
        
        if weight and last_best and weight > last_best.weight_kg:
            is_pr = True
        elif weight and not last_best:
            is_pr = True
        
        # Get exercise for muscle group
        muscle_group = data.get('muscle_group')
        if exercise_id:
            ex = ProgramExercise.query.get(exercise_id)
            if ex:
                muscle_group = ex.muscle_group
        
        # Calculate if target was completed
        completed_target = False
        if target_reps and reps:
            # All sets within 1 rep of target = completed
            completed_target = all(r >= (target_reps - 1) for r in reps)
        
        log = ExerciseLog(
            user_id=current_user.id,
            exercise_id=exercise_id,
            date=date.today(),
            exercise_name=exercise_name,
            muscle_group=muscle_group,
            sets_completed=len(reps),
            weight_kg=weight,
            rpe=rpe,
            feedback=feedback,
            is_pr=is_pr,
            # DUP tracking
            day_type=day_type,
            target_reps=target_reps,
            target_rpe=target_rpe,
            completed_target=completed_target
        )
        log.set_reps_array(reps)
        
        db.session.add(log)
        
        # Smart weight update based on DUP logic
        if exercise_id and weight:
            ex = ProgramExercise.query.get(exercise_id)
            if ex:
                # Get increment for this exercise type
                increment = _get_increment_for_exercise(exercise_name)
                
                if completed_target and rpe and target_rpe and rpe <= target_rpe + 1:
                    # Completed with good RPE -> increase
                    ex.suggested_weight = weight + increment
                elif not completed_target:
                    # Not completed -> maintain
                    ex.suggested_weight = weight
                else:
                    # Completed but RPE too high -> maintain
                    ex.suggested_weight = weight
        
        db.session.commit()
        
        response = {
            'success': True,
            'log_id': log.id,
            'is_pr': is_pr
        }
        
        if is_pr:
            response['pr_message'] = f"🎉 NUOVO PR! {exercise_name}: {weight}kg!"
        
        return jsonify(response)
    
    @app.route('/api/gym/complete-session', methods=['POST'])
    @token_required
    def complete_workout_session(current_user):
        """Complete a workout session"""
        data = request.get_json()
        
        workout_day_id = data.get('workout_day_id')
        duration_minutes = data.get('duration_minutes')
        overall_rpe = data.get('overall_rpe')
        feeling = data.get('feeling')  # great, good, okay, tired, exhausted
        notes = data.get('notes')
        
        # Calculate total volume
        today_logs = ExerciseLog.query.filter_by(
            user_id=current_user.id,
            date=date.today()
        ).all()
        
        total_volume = 0
        prs = []
        for log in today_logs:
            if log.weight_kg and log.reps_per_set:
                reps = log.get_reps_array()
                total_volume += log.weight_kg * sum(reps)
            if log.is_pr:
                prs.append(f"{log.exercise_name} {log.weight_kg}kg")
        
        # Generate Lou comment
        lou_comment = _generate_lou_session_comment(current_user, total_volume, prs, feeling, overall_rpe)
        
        session = WorkoutSession(
            user_id=current_user.id,
            workout_day_id=workout_day_id,
            date=date.today(),
            duration_minutes=duration_minutes,
            total_volume=total_volume,
            overall_rpe=overall_rpe,
            feeling=feeling,
            notes=notes,
            lou_comment=lou_comment,
            prs_achieved=json.dumps(prs) if prs else None
        )
        
        db.session.add(session)
        db.session.commit()
        
        return jsonify({
            'success': True,
            'session_id': session.id,
            'total_volume': total_volume,
            'prs': prs,
            'lou_comment': lou_comment
        })
    
    def _generate_lou_session_comment(user, volume, prs, feeling, rpe):
        """Generate Lou's post-session comment"""
        if prs:
            return f"YESSS! {len(prs)} PR oggi! 🎉 {', '.join(prs)}. Sei una macchina! 💪🔥"
        elif feeling in ['great', 'good'] and rpe and rpe >= 7:
            return f"Ottima sessione! {volume:.0f}kg di volume totale. Il corpo risponde bene, continua così! 🍑"
        elif feeling in ['tired', 'exhausted']:
            return "Hai dato tutto, ma ascolta il corpo. Domani recupero e stretching! 💜"
        else:
            return f"Sessione completata! {volume:.0f}kg totali. Ogni allenamento ti avvicina all'obiettivo! 💪"
    
    @app.route('/api/gym/intensity', methods=['POST'])
    @token_required
    def adjust_intensity(current_user):
        """Adjust global intensity modifier"""
        data = request.get_json()
        modifier = data.get('intensity_modifier', 1.0)
        
        # Clamp between 0.6 and 1.3
        modifier = max(0.6, min(1.3, modifier))
        
        profile = GymProfile.query.filter_by(user_id=current_user.id).first()
        if profile:
            profile.intensity_modifier = modifier
            db.session.commit()
        
        labels = {
            0.6: 'Molto leggero',
            0.7: 'Leggero', 
            0.8: 'Moderato',
            0.9: 'Normale -',
            1.0: 'Normale',
            1.1: 'Spinta',
            1.2: 'Beast Mode',
            1.3: 'Massacro'
        }
        
        closest_label = labels.get(round(modifier, 1), 'Normale')
        
        return jsonify({
            'success': True,
            'intensity_modifier': modifier,
            'label': closest_label
        })
    
    @app.route('/api/gym/stats', methods=['GET'])
    @token_required
    def get_gym_stats(current_user):
        """Get workout statistics"""
        days = request.args.get('days', 30, type=int)
        start_date = date.today() - timedelta(days=days)
        
        # Sessions
        sessions = WorkoutSession.query.filter(
            WorkoutSession.user_id == current_user.id,
            WorkoutSession.date >= start_date
        ).all()
        
        # Exercise logs
        logs = ExerciseLog.query.filter(
            ExerciseLog.user_id == current_user.id,
            ExerciseLog.date >= start_date
        ).all()
        
        # Calculate stats
        total_sessions = len(sessions)
        total_volume = sum(s.total_volume or 0 for s in sessions)
        total_time = sum(s.duration_minutes or 0 for s in sessions)
        prs_count = len([l for l in logs if l.is_pr])
        
        # Volume by muscle group
        volume_by_muscle = {}
        for log in logs:
            if log.muscle_group and log.weight_kg:
                reps = sum(log.get_reps_array()) if log.reps_per_set else 0
                vol = log.weight_kg * reps
                volume_by_muscle[log.muscle_group] = volume_by_muscle.get(log.muscle_group, 0) + vol
        
        # Streak
        streak = 0
        check_date = date.today()
        while True:
            has_session = WorkoutSession.query.filter_by(
                user_id=current_user.id,
                date=check_date
            ).first()
            if has_session:
                streak += 1
                check_date -= timedelta(days=1)
            else:
                break
        
        return jsonify({
            'period_days': days,
            'total_sessions': total_sessions,
            'total_volume_kg': round(total_volume, 1),
            'total_time_minutes': total_time,
            'prs_count': prs_count,
            'avg_session_volume': round(total_volume / total_sessions, 1) if total_sessions else 0,
            'volume_by_muscle': volume_by_muscle,
            'current_streak': streak
        })
    
    @app.route('/api/gym/weekly-report', methods=['GET'])
    @token_required
    def get_gym_weekly_report(current_user):
        """Get or generate weekly report"""
        # Get current week boundaries
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        week_end = week_start + timedelta(days=6)
        
        # Check if report exists
        report = GymWeeklyReport.query.filter_by(
            user_id=current_user.id,
            week_start=week_start
        ).first()
        
        if not report:
            # Generate report
            report = _generate_weekly_report(current_user, week_start, week_end)
        
        return jsonify({
            'week_start': week_start.isoformat(),
            'week_end': week_end.isoformat(),
            'sessions_planned': report.sessions_planned,
            'sessions_completed': report.sessions_completed,
            'total_volume_kg': report.total_volume_kg,
            'total_duration_min': report.total_duration_min,
            'prs': json.loads(report.prs_achieved) if report.prs_achieved else [],
            'avg_rpe': report.avg_rpe,
            'muscle_progress': json.loads(report.muscle_progress) if report.muscle_progress else {},
            'lou_message': report.lou_message,
            'user_choice': report.user_choice
        })
    
    def _generate_weekly_report(user, week_start, week_end):
        """Generate weekly report with Lou's analysis"""
        # Get sessions this week
        sessions = WorkoutSession.query.filter(
            WorkoutSession.user_id == user.id,
            WorkoutSession.date >= week_start,
            WorkoutSession.date <= week_end
        ).all()
        
        # Get program for planned sessions
        program = WorkoutProgram.query.filter_by(user_id=user.id, is_active=True).first()
        planned = len(program.days.all()) if program else 0
        
        # Calculate stats
        completed = len(sessions)
        total_volume = sum(s.total_volume or 0 for s in sessions)
        total_duration = sum(s.duration_minutes or 0 for s in sessions)
        avg_rpe = sum(s.overall_rpe or 0 for s in sessions) / completed if completed else 0
        
        # PRs this week
        logs = ExerciseLog.query.filter(
            ExerciseLog.user_id == user.id,
            ExerciseLog.date >= week_start,
            ExerciseLog.date <= week_end,
            ExerciseLog.is_pr == True
        ).all()
        prs = [f"{l.exercise_name} {l.weight_kg}kg" for l in logs]
        
        # Generate Lou message
        if completed == 0:
            lou_message = "Nessun allenamento questa settimana... Va tutto bene? Sono qui se vuoi parlarne 💜"
        elif completed >= planned:
            if prs:
                lou_message = f"SETTIMANA PERFETTA! {completed}/{planned} sessioni + {len(prs)} PR! Sei una bestia! 🔥🍑"
            else:
                lou_message = f"Tutti gli allenamenti completati! {completed}/{planned}. La costanza paga, continua così! 💪"
        elif completed >= planned * 0.5:
            lou_message = f"{completed}/{planned} sessioni - buon lavoro! La prossima settimana puntiamo al 100%? 🎯"
        else:
            lou_message = f"Solo {completed}/{planned} questa settimana. Ricorda: anche poco è meglio di niente. Ce la facciamo! 💜"
        
        if avg_rpe > 8.5:
            lou_message += "\n⚠️ RPE alto - considera un deload la prossima settimana."
        
        report = GymWeeklyReport(
            user_id=user.id,
            program_id=program.id if program else None,
            week_number=program.current_week if program else 1,
            week_start=week_start,
            week_end=week_end,
            sessions_planned=planned,
            sessions_completed=completed,
            total_volume_kg=total_volume,
            total_duration_min=total_duration,
            prs_achieved=json.dumps(prs),
            avg_rpe=round(avg_rpe, 1),
            lou_message=lou_message
        )
        
        db.session.add(report)
        db.session.commit()
        
        return report
    
    @app.route('/api/gym/weekly-report/choice', methods=['POST'])
    @token_required
    def set_weekly_choice(current_user):
        """Set user's choice for next week"""
        data = request.get_json()
        choice = data.get('choice')  # push, maintain, deload
        
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        
        report = GymWeeklyReport.query.filter_by(
            user_id=current_user.id,
            week_start=week_start
        ).first()
        
        if report:
            report.user_choice = choice
            
            # Adjust intensity based on choice
            profile = GymProfile.query.filter_by(user_id=current_user.id).first()
            if profile:
                if choice == 'push':
                    profile.intensity_modifier = min(1.2, profile.intensity_modifier + 0.1)
                elif choice == 'deload':
                    profile.intensity_modifier = 0.7
                else:
                    profile.intensity_modifier = 1.0
            
            db.session.commit()
        
        return jsonify({'success': True, 'choice': choice})
    
    return app


def _get_readiness_recommendation(readiness, fatigue, garmin_recovery):
    """Genera raccomandazione allenamento basata sui punteggi"""
    if fatigue and fatigue >= 8:
        return "[STOP] Riposo consigliato - fatica muscolare alta"
    
    if fatigue and fatigue >= 6 and (not garmin_recovery or garmin_recovery < 60):
        return "[REST] Giornata di recupero - ascolta il corpo"
    
    if readiness is None:
        if fatigue:
            if fatigue <= 3:
                return "[GO] Pronto per allenamento intenso"
            elif fatigue <= 5:
                return "[OK] OK per allenamento normale"
            elif fatigue <= 7:
                return "[LIGHT] Meglio attivita leggera"
            else:
                return "[REST] Riposo consigliato"
        elif garmin_recovery:
            if garmin_recovery >= 70:
                return "[GO] Recovery alto - via libera!"
            elif garmin_recovery >= 50:
                return "[OK] Recovery ok - allenamento moderato"
            else:
                return "[LIGHT] Recovery basso - attivita leggera"
        return "[INFO] Compila i check-in per consigli personalizzati"
    
    if readiness >= 80:
        return "[GO] Pronto per allenamento intenso"
    elif readiness >= 65:
        return "[OK] OK per allenamento normale"
    elif readiness >= 50:
        return "[LIGHT] Meglio attivita leggera"
    elif readiness >= 35:
        return "[YOGA] Recupero attivo consigliato"
    else:
        return "[REST] Giornata di riposo"


def _metric_to_dict(m: DailyMetric) -> dict:
    """Converte DailyMetric in dict"""
    return {
        'date': m.date.isoformat(),
        'scores': {
            'recovery': m.recovery_score,
            'strain': m.strain_score,
            'sleep_performance': m.sleep_performance
        },
        'heart': {
            'resting_hr': m.resting_hr,
            'min_hr': m.min_hr,
            'max_hr': m.max_hr,
            'hrv_last_night': m.hrv_last_night
        },
        'body_battery': {
            'high': m.body_battery_high,
            'low': m.body_battery_low,
            'charged': m.body_battery_charged,
            'drained': m.body_battery_drained
        },
        'sleep': {
            'total_hours': round(m.sleep_seconds / 3600, 1) if m.sleep_seconds else None,
            'deep_hours': round(m.deep_sleep_seconds / 3600, 1) if m.deep_sleep_seconds else None,
            'light_hours': round(m.light_sleep_seconds / 3600, 1) if m.light_sleep_seconds else None,
            'rem_hours': round(m.rem_sleep_seconds / 3600, 1) if m.rem_sleep_seconds else None,
            'awake_hours': round(m.awake_seconds / 3600, 1) if m.awake_seconds else None,
            'score': m.sleep_score,
            'start': m.sleep_start.strftime('%H:%M') if m.sleep_start else None,
            'end': m.sleep_end.strftime('%H:%M') if m.sleep_end else None
        },
        'stress': {
            'average': m.stress_avg,
            'max': m.stress_max
        },
        'activity': {
            'steps': m.steps,
            'calories': m.total_calories,
            'active_calories': m.active_calories,
            'distance_km': round(m.distance_meters / 1000, 2) if m.distance_meters else None,
            'moderate_minutes': m.moderate_intensity_minutes,
            'vigorous_minutes': m.vigorous_intensity_minutes
        },
        'respiration': {
            'average': m.avg_respiration,
            'min': m.min_respiration,
            'max': m.max_respiration
        },
        'spo2': {
            'average': m.avg_spo2,
            'min': m.min_spo2
        }
    }


# Entry point
app = create_app()

if __name__ == '__main__':
    app.run(debug=True, port=5000)# Updated Wed Dec 10 11:51:30 UTC 2025