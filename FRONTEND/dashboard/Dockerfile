# Stage 1: Build Vite project
FROM node:22-alpine AS builder

ARG ENV_FILE=.env.stage

WORKDIR /app

# Copy dependencies first (better layer caching)
COPY package*.json ./
RUN npm install

# Copy source code and build
COPY . .

COPY ${ENV_FILE} .env

RUN npm run build

# Stage 2: Run with Nginx
FROM nginx:alpine

# Remove default nginx html
RUN rm -rf /usr/share/nginx/html/*

# Copy built files from builder
COPY --from=builder /app/dist /usr/share/nginx/html

# Copy custom nginx config (optional, if you have routes in React/Vue)
COPY default.conf /etc/nginx/conf.d/default.conf

EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
