from fastapi import APIRouter, HTTPException, Depends
from typing import List, Optional
import pandas as pd
import xgboost as xgb
import pickle
import asyncio
import time
from pathlib import Path
from schemas import ForecastSale, HistoricalSale
import logging

router = APIRouter(prefix="/sales", tags=["Sales Forecasting"])

# Lazy-loading ML Asset Manager to reduce memory usage at startup
class MLAssetManager:
    """
    Lazy loader for ML assets.
    """
    # The assets live next to the backend package. Resolving them relative to
    # the CWD worked only when the process was started from the backend
    # directory; any other entrypoint (a container WORKDIR, a test runner,
    # a management command) silently looked in the wrong place and 500'd.
    BASE_DIR = Path(__file__).resolve().parent.parent
    MODEL_PATH = BASE_DIR / "xgboost_sales_model.pkl"
    DATA_DIR = BASE_DIR / "datasets"

    def __init__(self):
        self._assets = {}
        self._lock = asyncio.Lock()
        self._loaded = False

    async def _load_assets(self):
        """Load all ML assets into memory (called once on first access)."""
        if self._loaded:
            return

        async with self._lock:
            # Double-check after acquiring lock
            if self._loaded:
                return

            print("🔄 Lazy loading ML assets...")
            start_time = time.time()

            try:
                self._assets["walmart_model"] = await asyncio.to_thread(
                    pickle.load, open(self.MODEL_PATH, "rb")
                )
                self._assets["df_test"] = await asyncio.to_thread(
                    pd.read_csv, self.DATA_DIR / "test.csv"
                )
                self._assets["df_features"] = await asyncio.to_thread(
                    pd.read_csv, self.DATA_DIR / "features.csv"
                )
                self._assets["df_stores"] = await asyncio.to_thread(
                    pd.read_csv, self.DATA_DIR / "stores.csv"
                )
                self._assets["df_train"] = await asyncio.to_thread(
                    pd.read_csv, self.DATA_DIR / "clean_data.csv"
                )
                
                self._loaded = True
                elapsed = time.time() - start_time
                print(f"✅ ML assets loaded successfully in {elapsed:.2f}s")
            except Exception as e:
                print(f"⚠️ Failed to load ML assets: {e}")
                raise
    
    async def get(self, key: str):
        """Get an asset by key, loading all assets if not yet loaded."""
        if not self._loaded:
            await self._load_assets()
        return self._assets.get(key)

    async def get_or_503(self, key: str):
        """Get an asset, or raise a 503 that says why it is unavailable.

        The ML assets are large binaries that are not always deployed. A
        bare `FileNotFoundError` from the loader became an opaque 500 with
        no CORS header, which the browser reported as a CORS failure --
        hiding the real cause from the reader and from the console.
        """
        try:
            return await self.get(key)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503,
                detail=(
                    "The sales-forecasting assets are not deployed "
                    f"(missing {exc.filename}). This feature needs the "
                    "model and dataset files, which are not part of the "
                    "standard deployment."
                ),
            ) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"The sales-forecasting assets could not be loaded: {exc}",
            ) from exc
    
    def get_sync(self, key: str):
        """Synchronous getter for assets (only works if already loaded)."""
        return self._assets.get(key)
    
    def clear(self):
        """Clear all loaded assets to free memory."""
        self._assets.clear()
        self._loaded = False
        print("🗑️ ML assets cleared from memory.")

# Global ML asset manager (lazy-loaded)
ml_assets = MLAssetManager()

def prepare_features_for_forecast(df: pd.DataFrame) -> pd.DataFrame:
    """
    Replicates the feature engineering steps from the notebook for the test data.
    """
    df_copy = df.copy()

    df_copy['Date'] = pd.to_datetime(df_copy['Date'])
    df_copy['week'] = df_copy['Date'].dt.isocalendar().week
    df_copy['month'] = df_copy['Date'].dt.month
    df_copy['year'] = df_copy['Date'].dt.year 

    super_bowl_dates = ['2023-02-12', '2024-02-11', '2025-02-10', '2026-02-08']
    labor_day_dates = ['2023-09-10', '2024-09-09', '2025-09-07', '2026-09-06']
    thanksgiving_dates = ['2023-11-26', '2024-11-25', '2025-11-23', '2026-11-29']
    christmas_dates = ['2023-12-31', '2024-12-30', '2025-12-28', '2026-12-27']

    df_copy['Super_Bowl'] = df_copy['Date'].isin([pd.to_datetime(d) for d in super_bowl_dates])
    df_copy['Labor_Day'] = df_copy['Date'].isin([pd.to_datetime(d) for d in labor_day_dates])
    df_copy['Thanksgiving'] = df_copy['Date'].isin([pd.to_datetime(d) for d in thanksgiving_dates])
    df_copy['Christmas'] = df_copy['Date'].isin([pd.to_datetime(d) for d in christmas_dates])

    df_copy['IsHoliday'] = df_copy['IsHoliday'].astype(int)
    holiday_cols = ['Super_Bowl', 'Labor_Day', 'Thanksgiving', 'Christmas']
    for col in holiday_cols:
        df_copy[col] = df_copy[col].astype(bool)

    df_copy = pd.get_dummies(df_copy, columns=['Type'], drop_first=True)

    markdown_cols = ['MarkDown1', 'MarkDown2', 'MarkDown3', 'MarkDown4', 'MarkDown5']
    for col in markdown_cols:
        df_copy[col] = df_copy[col].fillna(0)

    df_copy = df_copy.drop('Date', axis=1)
    return df_copy

@router.get("/historical", response_model=List[HistoricalSale])
async def get_historical_sales():
    """
    Endpoint to provide aggregated historical weekly sales data
    from the beginning of 2024 up to the end of October 2025.
    """
    df_train = await ml_assets.get_or_503('df_train')
    if df_train is None:
        raise HTTPException(status_code=500, detail="Historical data is not available.")

    historical_df = df_train.copy()
    
    historical_df['Date'] = pd.to_datetime(historical_df['Date'])

    mask = (historical_df['Date'].dt.year == 2024) | \
           ((historical_df['Date'].dt.year == 2025) & (historical_df['Date'].dt.month <= 10))
    
    filtered_df = historical_df[mask]

    if filtered_df.empty:
        return []

    # Group by date and sum the weekly sales from all stores/departments
    daily_sales = filtered_df.groupby('Date')['Weekly_Sales'].sum().reset_index()
    
    # Format the date back to a string for the JSON response
    daily_sales['Date'] = daily_sales['Date'].dt.strftime('%Y-%m-%d')

    return daily_sales.to_dict(orient='records')

@router.get("/forecast", response_model=List[ForecastSale])
async def get_sales_forecast():
    """
    Endpoint to forecast Walmart sales for November and December 2025.
    It reads the test data, processes it, and returns the aggregated daily forecast.
    """
    model = await ml_assets.get_or_503('walmart_model')
    if model is None:
        raise HTTPException(status_code=500, detail="Forecasting model is not available.")

    # Merge datasets (lazy loaded with the model)
    df_test = await ml_assets.get_or_503('df_test')
    df_features = await ml_assets.get_or_503('df_features')
    df_stores = await ml_assets.get_or_503('df_stores')
    
    test_full = df_test.merge(df_features, on=['Store', 'Date', 'IsHoliday'], how='left')
    test_full = test_full.merge(df_stores, on=['Store'], how='left')

    # Filter for November and December 2025
    test_full['Date'] = pd.to_datetime(test_full['Date'])
    forecast_df = test_full[
        (test_full['Date'].dt.year == 2025) & 
        (test_full['Date'].dt.month.isin([11, 12]))
    ].copy() 

    if forecast_df.empty:
        return {"message": "No data available for November and December 2025 in the test set."}

    # Prepare features
    X_forecast = prepare_features_for_forecast(forecast_df)

    # Align columns to match the training data order
    training_cols = model.get_booster().feature_names
    X_forecast = X_forecast[training_cols]

    # Make predictions
    predictions = model.predict(X_forecast)
    
    # Add predictions to the dataframe
    forecast_df['Predicted_Sales'] = predictions

    daily_forecast = forecast_df.groupby('Date')['Predicted_Sales'].sum().reset_index()
    daily_forecast['Date'] = daily_forecast['Date'].dt.strftime('%Y-%m-%d')

    return daily_forecast.to_dict(orient='records')
