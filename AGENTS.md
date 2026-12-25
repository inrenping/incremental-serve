
# Agents Guide

This document describes how to interact with and use this project effectively.

## Project Overview

**Incremental Serv** is the backend API for [Incremental](https://github.com/inrenping/incremental.icu), a fitness tracking platform.

### Key Features

- Multi-platform fitness data integration (Garmin CN/Global, COROS, Suunto)
- User authentication via Clerk (JWKS + HS256 fallback)
- Activity tracking, heart rate monitoring, sleep analysis
- Task management and async processing
- OSS file storage support (Supabase Storage, Aliyun OSS, AWS S3)
- OAuth 2.1 authorization server for AI clients (GPT Actions / MCP)

### Tech Stack

- **Framework**: FastAPI
- **Database**: PostgreSQL (SQLAlchemy ORM)
- **Task Queue**: APScheduler (in-process, lifespan-managed)
- **Auth**: Clerk JWKS verification + HS256 fallback JWT
- **Storage**: Supabase Storage / Aliyun OSS / AWS S3
- **Email**: Resend

## Project Structure

```
incremental-serve/
├── app/
│   ├── api/v1/endpoints/      # API route handlers (auth/user/garmin/coros/suunto/base/
│   │                          #   main/task/google/supabase/oauth/webhook…)
│   ├── core/                  # Core configurations & security (Clerk + JWT)
│   ├── db/                    # Database session management
│   ├── models/                # SQLAlchemy models
│   ├── services/              # Business logic layer
│   ├── utils/                 # Utility functions
│   └── main.py                # FastAPI entry point
├── tests/                     # Test files
├── requirements.txt           # Python dependencies
└── README.md                  # Project documentation
```

## Getting Started

### Installation

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Environment Setup

Copy `.env.example` to `.env` and configure:

- `DATABASE_URL` - PostgreSQL connection string
- `SECRET_KEY` - JWT signing key
- OAuth credentials (Google, GitHub)
- OSS configuration
- Resend API key

### Running

```bash
python -m uvicorn app.main:app --reload
```

## Code Conventions

### Code Generation

This project primarily uses **Google Gemini Assist** for code generation.

### PR Review

Pull requests trigger AI review when commented with: `/gemini-review`

## Key Modules

### API Endpoints

- `/api/v1/auth` - Authentication
- `/api/v1/user` - User management
- `/api/v1/garmin` - Garmin integration
- `/api/v1/coros` - Coros integration
- `/api/v1/google` - Google Calendar sync
- `/api/v1/task` - Task management

### Services

Located in [app/services/](file:///home/inrenping/projects/github/incremental-serve/app/services)

## Working Principles

**Before executing any actual operations (modifying code, creating files, running commands, etc.), you must first confirm with the user. Only proceed after receiving explicit approval.** Read-only operations such as analysis, reading, and searching do not require confirmation.

## Development Workflow

1. Keep code consistent with existing patterns
2. Follow FastAPI best practices
3. Use Pydantic models for request/response validation
4. Add tests for new features when possible
