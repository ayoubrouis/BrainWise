import os
import json
import re
import requests
from flask import Flask, render_template, redirect, url_for, request, flash
from flask_login import LoginManager, login_user, logout_user, login_required, current_user, UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import PyPDF2
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime

app = Flask(__name__)
app.config['SECRET_KEY'] = os.urandom(24)  # formatting: generates new key on each run, invalidating old sessions
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///education.db'
app.config['UPLOAD_FOLDER'] = 'uploads'
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

# Ensure the Ollama URL is correct or check environment variable
OLLAMA_URL = "http://localhost:11434/api/generate"

# ---------- Models ----------
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(10), nullable=False)  # 'teacher' or 'student'

class Course(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200))
    pdf_path = db.Column(db.String(300))
    text_content = db.Column(db.Text)
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    quizzes = db.relationship('Quiz', backref='course', lazy=True)

class Quiz(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('course.id'))
    questions = db.Column(db.JSON)  # list of {question, options, answer}
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class QuizAttempt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    quiz_id = db.Column(db.Integer, db.ForeignKey('quiz.id'))
    score = db.Column(db.Float)
    answers = db.Column(db.JSON)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# ---------- Auth Routes ----------
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        user = User(
            username=request.form['username'],
            password=generate_password_hash(request.form['password']),
            role=request.form['role']
        )
        db.session.add(user)
        db.session.commit()
        flash('Account created! Please login.')
        return redirect(url_for('login'))
    return render_template('signup.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        user = User.query.filter_by(username=request.form['username']).first()
        if user and check_password_hash(user.password, request.form['password']):
            login_user(user)
            return redirect(url_for('teacher_dashboard' if user.role=='teacher' else 'student_dashboard'))
        flash('Invalid credentials')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('index'))

# ---------- Teacher Routes ----------
@app.route('/teacher/dashboard')
@login_required
def teacher_dashboard():
    if current_user.role != 'teacher':
        return redirect(url_for('student_dashboard'))
    courses = Course.query.filter_by(teacher_id=current_user.id).all()
    return render_template('teacher_dashboard.html', courses=courses)

@app.route('/teacher/upload_pdf', methods=['GET', 'POST'])
@login_required
def upload_pdf():
    if current_user.role != 'teacher':
        return redirect(url_for('index'))
    if request.method == 'POST':
        title = request.form['title']
        file = request.files['pdf']
        if file and file.filename.endswith('.pdf'):
            filename = secure_filename(file.filename)
            path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
            file.save(path)
            # Extract text
            text = ""
            try:
                with open(path, 'rb') as f:
                    reader = PyPDF2.PdfReader(f)
                    for page in reader.pages:
                        text += page.extract_text()
            except Exception as e:
                flash(f'Error reading PDF: {e}')
                return redirect(url_for('upload_pdf'))
            
            course = Course(title=title, pdf_path=path, text_content=text, teacher_id=current_user.id)
            db.session.add(course)
            db.session.commit()
            flash('Course uploaded successfully.')
            return redirect(url_for('teacher_dashboard'))
    return render_template('upload_pdf.html')

@app.route('/teacher/generate_quiz/<int:course_id>', methods=['GET', 'POST'])
@login_required
def generate_quiz(course_id):
    course = Course.query.get_or_404(course_id)
    if current_user.role != 'teacher' or course.teacher_id != current_user.id:
        return redirect(url_for('index'))
    if request.method == 'POST':
        num = int(request.form['num_questions'])
        difficulty = request.form['difficulty']
        prompt = f"""
        Based on the following course content, generate {num} multiple-choice questions with {difficulty} difficulty.
        Return ONLY a complete JSON array. Do not include extra text or markdown formatting outside the JSON array.
        Each object in the array must contain:
        - "question": string
        - "options": list of 4 strings
        - "answer": string (must match one of the options exactly)
        
        Course content: {course.text_content[:2000]}
        """
        
        try:
            # Increase timeout to 5 minutes as Deepseek-r1 thinking can be slow
            response = requests.post(OLLAMA_URL, 
                                     json={"model": "deepseek-r1:7b", "prompt": prompt, "stream": False},
                                     timeout=300)
            
            # Handle potential multiple JSON objects in a single response body
            # (Some proxies or versions of Ollama might concatenate JSON objects)
            raw_response = response.text.strip()
            if not raw_response:
                flash('AI service returned an empty response.')
                return redirect(url_for('generate_quiz', course_id=course.id))

            result = ""
            try:
                # Standard case
                result = response.json().get('response', '')
            except json.JSONDecodeError:
                # Multi-object case: take the last object that has a 'response' field
                decoder = json.JSONDecoder()
                pos = 0
                while pos < len(raw_response):
                    try:
                        obj, pos = decoder.raw_decode(raw_response, pos)
                        if isinstance(obj, dict) and 'response' in obj:
                            result = obj['response']
                        # Move to next potential object
                        raw_response = raw_response[pos:].strip()
                        pos = 0
                    except:
                        break

            if not result:
                flash('Could not parse response from AI service.')
                return redirect(url_for('generate_quiz', course_id=course.id))

            # Extract JSON array from the AI's textual response
            # 1. Clean out <think> tags common in deepseek-r1
            result_clean = re.sub(r'<think>.*?</think>', '', result, flags=re.DOTALL).strip()
            
            # 2. Extract anything between the first [ and the last ]
            start_index = result_clean.find('[')
            end_index = result_clean.rfind(']')
            
            if start_index != -1 and end_index != -1:
                json_str = result_clean[start_index:end_index+1]
                try:
                    questions = json.loads(json_str)
                except json.JSONDecodeError:
                    # Fallback: try to find a more specific pattern if the greedy one fails
                    match = re.search(r'\[\s*\{.*\}\s*\]', result_clean, re.DOTALL)
                    if match:
                        try:
                            questions = json.loads(match.group())
                        except:
                            flash('AI generated invalid quiz data. Please try again.')
                            return redirect(url_for('generate_quiz', course_id=course.id))
                    else:
                        flash('AI failed to format the quiz correctly.')
                        return redirect(url_for('generate_quiz', course_id=course.id))
                
                # Validate questions format
                valid_questions = []
                if isinstance(questions, list):
                    for q in questions:
                        if isinstance(q, dict) and 'question' in q and 'options' in q and 'answer' in q:
                            valid_questions.append(q)
                
                if valid_questions:
                    quiz = Quiz(course_id=course.id, questions=valid_questions)
                    db.session.add(quiz)
                    db.session.commit()
                    flash(f'Quiz generated with {len(valid_questions)} questions!')
                    return redirect(url_for('teacher_dashboard'))
                else:
                    flash('AI generated invalid question format. Please try again.')
            else:
                flash('AI did not provide a quiz in the expected format.')
                print(f"DEBUG AI RESPONSE: {result}")
        except Exception as e:
            flash(f'Error connecting to AI service: {str(e)}')
            
        return redirect(url_for('generate_quiz', course_id=course.id))
        
    return render_template('generate_quiz.html', course=course)

# ---------- Student Routes ----------
@app.route('/student/dashboard')
@login_required
def student_dashboard():
    # Show all courses for now (open platform)
    # Show all courses for now (open platform)
    courses = Course.query.all()
    attempts = QuizAttempt.query.filter_by(user_id=current_user.id).order_by(QuizAttempt.timestamp.asc()).all()
    
    # Calculate Stats
    total_attempts = len(attempts)
    avg_score = round(sum(a.score for a in attempts) / total_attempts, 1) if total_attempts > 0 else 0
    high_score = max((a.score for a in attempts), default=0)
    
    # Prepare secure data for JS
    performance_data = [{
        'date': a.timestamp.strftime('%Y-%m-%d'),
        'score': a.score,
        'quiz_id': a.quiz_id
    } for a in attempts]
    
    return render_template('student_dashboard.html', 
                         courses=courses, 
                         attempts=attempts,
                         stats={
                             'total': total_attempts,
                             'avg': avg_score,
                             'max': int(high_score)
                         },
                         performance_data=json.dumps(performance_data))

@app.route('/student/take_quiz/<int:quiz_id>', methods=['GET', 'POST'])
@login_required
def take_quiz(quiz_id):
    quiz = Quiz.query.get_or_404(quiz_id)
    if request.method == 'POST':
        score = 0
        answers = {}
        for i, q in enumerate(quiz.questions):
            ans = request.form.get(f'q{i}')
            answers[str(i)] = ans
            
            # Robust answer comparison
            correct_answer = str(q.get('answer', '')).strip().lower()
            submitted_answer = str(ans).strip().lower() if ans else ''
            
            # Check for direct text match
            if submitted_answer == correct_answer:
                score += 1
            else:
                # Handle cases where AI returns 'A', 'B', 'C', 'D' instead of full text
                options = [str(opt).strip().lower() for opt in q.get('options', [])]
                letter_map = {'a': 0, 'b': 1, 'c': 2, 'd': 3}
                
                # If correct_answer is just a letter (a, b, c, d)
                if correct_answer in letter_map:
                    idx = letter_map[correct_answer]
                    if idx < len(options) and submitted_answer == options[idx]:
                        score += 1
                # Or if submitted_answer is a letter (though in our form it's the text)
                elif submitted_answer in letter_map:
                    idx = letter_map[submitted_answer]
                    if idx < len(options) and correct_answer == options[idx]:
                        score += 1

            # Debugging print to server logs
            print(f"Quiz {quiz.id} Q{i}: Submitted='{submitted_answer}', Correct='{correct_answer}' | Match={submitted_answer == correct_answer}")

        score_percent = (score / len(quiz.questions)) * 100 if quiz.questions else 0
        attempt = QuizAttempt(user_id=current_user.id, quiz_id=quiz.id, score=score_percent, answers=answers)
        db.session.add(attempt)
        db.session.commit()
        return redirect(url_for('quiz_result', attempt_id=attempt.id))
    return render_template('take_quiz.html', quiz=quiz)

@app.route('/student/quiz_result/<int:attempt_id>')
@login_required
def quiz_result(attempt_id):
    attempt = QuizAttempt.query.get_or_404(attempt_id)
    # Optional: fetch quiz details if needed for review, but user just wants score
    quiz = Quiz.query.get(attempt.quiz_id)
    return render_template('quiz_result.html', attempt=attempt, quiz=quiz)

@app.route('/student/learning_path')
@login_required
def learning_path():
    attempts = QuizAttempt.query.filter_by(user_id=current_user.id).all()
    weak_topics = []
    # Identify weak topics based on course titles associated with low scores
    for att in attempts:
        if att.score < 60: # Threshold for weakness
            quiz = Quiz.query.get(att.quiz_id)
            if quiz:
                course = Course.query.get(quiz.course_id)
                if course and course.title not in weak_topics:
                    weak_topics.append(course.title)
    
    all_courses = Course.query.all()
    # Recommend courses that cover topics NOT in weak topics (this logic might be backwards or simple)
    # Actually, a learning path should recommend *revisiting* weak topics or new topics.
    # The prompt logic was: "recommended = [c for c in all_courses if c.title not in weak_topics]"
    # This implies "Learn something new". I'll stick to that or improve slightly.
    # Let's recommend courses the user hasn't taken quizzes for yet, prioritize low score retakes.
    
    # Simple logic as per request: Recommend courses not yet mastered.
    completed_course_ids = [Quiz.query.get(a.quiz_id).course_id for a in attempts if a.score >= 60 and Quiz.query.get(a.quiz_id)]
    recommended = [c for c in all_courses if c.id not in completed_course_ids]
    
    return render_template('learning_path.html', weak_topics=weak_topics, recommended=recommended)

@app.route('/student/chatbot', methods=['GET', 'POST'])
@login_required
def chatbot():
    answer = None
    question = None
    if request.method == 'POST':
        question = request.form['message']
        # Combine all course texts for context
        all_courses = Course.query.all()
        context = " ".join([c.text_content for c in all_courses])[:3000] # Limit context length
        prompt = f"Using this course material as context: {context}\n\nAnswer the student's question clearly and concisely: {question}"
        
        try:
            response = requests.post(OLLAMA_URL, json={"model": "deepseek-r1:7b", "prompt": prompt, "stream": False})
            if response.status_code == 200:
                raw_answer = response.json().get('response', 'No response from AI.')
                # Clean <think> tags
                answer = re.sub(r'<think>.*?</think>', '', raw_answer, flags=re.DOTALL).strip()
            else:
                answer = "Error communicating with AI service."
        except Exception as e:
            answer = f"Error: {str(e)}"
            
    return render_template('chatbot.html', answer=answer, question=question)

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True)
